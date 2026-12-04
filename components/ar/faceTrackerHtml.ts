/**
 * Self-contained page that runs MediaPipe Face Landmarker on the front camera and
 * renders makeup. Runs fully on-device: frames are never stored or sent.
 *
 * Rendering (AR_SPEC 6-4, 6-5, PBR_DEMO_SPEC 6): the 468-point face mesh is drawn with the
 * canonical model's UVs (components/ar/faceUV.ts), so masks painted once in UV space stay on
 * the lips, cheeks and lids when the head turns. Mouth and eyes are holes in the mesh.
 * Lips are layered, not painted over (AR_SPEC 6-5-3): the camera pixel is light × shading × bare-lip
 * color, and lipstick only changes the lip color. The page measures the bare-lip color, builds the
 * lipstick layer on top of it (opaque pigment covers it, sheer/gloss tints it like a dye) and
 * multiplies the camera pixel by layered / bare reflectance. Camera wrinkles, light and noise stay.
 * The product hex is the mid-tone. Sheen is the same colour, brighter; white GGX is only a small lower-
 * centre peak. Coverage = 1 - (1 - a1)^layers (6-7). Pixels outside the masks are discarded.
 * Each new camera frame is uploaded first and the landmarks are detected on that same frame, so
 * the makeup never trails the image. The lip outline is drawn in screen space each frame from the
 * smoothed landmarks (sharp corners, no mesh-triangle kinks), softened by the measured camera blur.
 * Paint darkens toward that outline (lip volume). Coverage fades slightly toward the inner (wet)
 * line and the mouth corners.
 * Light (6-6-1): color from background Gray World (selfie multiclass segmenter), direction
 * and strength from skin brightness vs. mesh normals, both every 0.5 s.
 * Foundation hairline: the same segmenter class 3 (face skin) vs class 1 (hair), ~400 ms while the
 * layer is on (skipped under 20 fps once a mask exists); newly visible skin rises faster than hair
 * appears. brightness foundHair is only the fallback when the segmenter is missing. Capture height
 * is capped (ideal 720, max 960). 1x is that full FOV with cover (no 9:16 sensor crop). Pinch
 * scales the WebGL and overlay canvases together (1–4× digital); below 1× would letterbox empty
 * pixels so it is not offered. Stream and MediaPipe stay running.
 * Requires WebGL; without it the page reports `unavailable` and the host shows swatches.
 * Double-tap the view to toggle a debug HUD (FPS, light estimate). Tune values in TUNING.
 *
 * Protocol
 *   host → page : {"type":"makeup","makeup":MakeupState} | {"type":"compare","value":boolean}
 *   page → host : {"type":"hello"} | {"type":"status","status":ArStatus,"detail"?:string}
 */
import { FACE_MOUTH_TRIANGLES, FACE_TRIANGLES, FACE_UV } from './faceUV';

export const MEDIAPIPE_VERSION = '1.1.1';

export type ArStatus = 'loading' | 'tracking' | 'no-face' | 'denied' | 'unavailable';

export const FACE_TRACKER_HTML = `<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no" />
<style>
  html, body { margin: 0; padding: 0; height: 100%; background: #000; overflow: hidden; touch-action: none; }
  #video { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
  canvas { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; transform-origin: 50% 50%; }
  #hud { position: absolute; left: 8px; top: 84px; padding: 6px 8px; border-radius: 6px; display: none;
         background: rgba(0,0,0,0.55); color: #fff; font: 11px/1.4 monospace; white-space: pre; pointer-events: none; }
  #lightBtn, #envBtn { position: absolute; right: 8px; top: 52%; display: none; padding: 9px 13px; border-radius: 18px;
              background: rgba(0,0,0,0.65); color: #fff; font: 13px sans-serif; z-index: 5; }
  #envBtn { top: 60%; }
</style>
</head>
<body>
<video id="video" playsinline muted autoplay></video>
<canvas id="canvas"></canvas>
<canvas id="overlay" style="pointer-events: none"></canvas>
<div id="hud"></div>
<div id="lightBtn"></div>
<div id="envBtn"></div>
<script type="module">
  const VERSION = '${MEDIAPIPE_VERSION}';
  const MODEL_URL = 'https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task';
  const SEG_MODEL_URL = 'https://storage.googleapis.com/mediapipe-models/image_segmenter/selfie_multiclass_256x256/float32/latest/selfie_multiclass_256x256.tflite';
  const FACE_UV = ${JSON.stringify(FACE_UV)};
  const FACE_TRIANGLES = ${JSON.stringify(FACE_TRIANGLES)};
  const FACE_MOUTH_TRIANGLES = ${JSON.stringify(FACE_MOUTH_TRIANGLES)};
  const NL = String.fromCharCode(10);

  // ── Tuning: adjust these on real devices ─────────────────────────────
  const TUNING = {
    // Screen-height targets keep the face near half the preview; separate exit limits prevent flicker.
    pose: { small: 0.35, smallExit: 0.39, large: 0.75, largeExit: 0.70, edge: 0.20, edgeExit: 0.16, yaw: 0.36, yawExit: 0.27, pitch: 0.18, pitchExit: 0.13, debounceMs: 800 },
    // One Euro on each point's offset from the raw face centre (the centre itself is unfiltered).
    smoothMinCutoff: 1.5,       // lower = steadier when still (more lag in expression changes)
    smoothBeta: 25,             // higher = less lag when the face changes shape or turns
    smoothDCutoff: 2.0,         // speed estimate cutoff: 1.0 made the filter open late when motion began
    // 11-11 phone (fps 16): makeup trailed a turning head. The anchors remove translation only, so a turn or tilt reached the
    // filter as a change of every offset. On: the rigid head pose (rotation, scale, translation, fitted on stable points) is
    // taken out before the filter and the current unfiltered pose put back, so only expression and noise are smoothed.
    smoothPose: true,
    // 눈꺼풀·홍채: 깜빡임은 약 100ms에 닫히는데, 얼굴 전체 값이면 아이라인이 실제 눈꺼풀보다 1~2프레임 늦는다.
    // beta와 속도 컷오프를 높이면 깜빡이는 그 프레임 안에서 필터가 열린다.
    eyeSmooth: { minCutoff: 3.0, beta: 200, dCutoff: 6.0 },
    blinkSmooth: 0.7,           // eyeBlink blendshape EMA weight of the new value (1 = no smoothing)
    blinkOpen: 0.35,            // blink score at or below this: lashes fully open
    blinkClosed: 0.8,           // blink score at or above this: lashes fully closed
    lashYawLean: 0.35,          // turned head (2.5D): strands lean toward where the eye surface faces, share of the strand length
    lashFadeSpan: 0.2,          // far eye of a turned head: lashes reach full strength this far above the cutoff (liner: 0.35), so the far eye keeps its lashes
    lashSweep: 0.6,             // strands bend toward the outer corner along their length (a C seen from the front); 0 = straight sticks
    lashFacingMin: 0.5,         // turned head: lowest eye facing used to undo the foreshortening of the lash height (1 / facing, at most 2x)
    lashTurnFrom: 0.92,         // eye facing (normal z) below this counts as turned; frontal eyes get no lean
    maskSize: 1024,             // UV mask texture size
    lipFeatherPx: 3,            // UV-space blur radii (≈ screen px at a normal distance)
    lipEdgePx: 2,               // outer lip line: crisp like a real lipstick edge
    // Screen-space outline softness = lipEdgeBlurK × measured camera blur (px), within [0.5, lipEdgeSoftMax]. 11-02 (survey: edge
    // 75% "too crisp"): 0.5 → 1.2. Offline, the paint edge was 2.1 px against ~8 px for the photo's own lip edge (0.27×).
    // The cap keeps a blurry video (blur 4) from smearing: 2.5 px is what 10-22 measured as matching the camera there.
    // 11-13 (user: softer outer edge, closer fit). The paint edge measured 5.4 px against 7.4 px for the bare lip's own edge; 9-tap kernel
    // (see 'soft' below) so a wider radius stays a smooth ramp. 1.5 x blur 2.16 = 3.2 px, capped at 3.0 (3.5 measured: skin-ring spill dE 5.3 vs 4.8 for 3.0, 3.0 before).
    lipEdgeBlurK: 1.5,
    lipEdgeSoftMax: 3.0,
    // Outer edge that scales with the lip (11-13 phone capture, close selfie: the paint edge read as a drawn line). The radius above is
    // a fixed ~3 px, 1% of the mouth width at close range, while a real lip edge blurs in proportion to the lip's size.
    // lipEdgeFeatherK x mean lip thickness (video px) is the wanted radius, lipEdgeSoftMaxK x thickness the cap (never below lipEdgeSoftMax).
    // lipEdgeInset [a, b, w]: the blurred outline is remapped smoothstep(a, b), so the paint thins out inside the lip line instead of
    // spilling onto skin; w = weight of a second, half-radius ring in the kernel (smooth ramp at a large radius). 0 / [0,1,0] = as before.
    // 11-15 (phone capture, close dark selfie: the lip area kept moving and read lumpy). 0.40 / 0.80 gave a 10-20 px radius at close range
    // that jumped with the per-frame thickness; now smaller, the thickness is smoothed (lipThickSmooth) and the kernel has 16 taps.
    lipEdgeFeatherK: 0.25,
    lipEdgeSoftMaxK: 0.45,
    lipEdgeInset: [0.08, 0.85, 0.4],
    lipThickSmooth: 0.15,       // per-frame share of the new thickness in the edge radius (1 = unsmoothed)
    // The camera-colour pull/push of the outline (lipEdgePull / lipEdgePushUp) used to switch vertices on and off at fixed confidence
    // thresholds each frame. Now its confidence is a ramp, and each vertex moves toward its target slowly and by a capped step.
    lipEdgePullSmooth: 0.15,    // per-frame share of the way to the new pull/push target (1 = jumps as before)
    lipEdgeStepMax: 0.04,       // largest change of one vertex's pull/push per frame, in lip thickness
    innerFadeStrength: 0,       // 0 = same coverage to the inner line (no 농도 그라데이션)
    // A real lipstick reaches the mouth corners (10-25 reference photo); 0.12 / 0.35 left the corner
    // tip at 0.22 of the lip's color on 60 real faces, now 0.50 together with lipFill.
    cornerFadeSize: 0.06,       // mouth-corner fade radius as a share of the mouth width
    cornerFadeStrength: 0.1,    // coverage lost right at the corners
    // The UV mask says where the lip is, not how much paint: its soft edge, the thin corner wedge and
    // the inner fade all read as half-painted lip. × this, capped at 1: full color up to a ~1 px
    // edge (outer 2 px of the lip 0.35 → 0.68 of the core color; LaPa miss 19.4% → 16.5%, spill
    // 15.7% → 18.4%).
    lipFill: 1.6,
    layersPerIntensity: 3,      // intensity slider → number of swipes (0.35 ≈ 1, 0.85 ≈ 2.5)
    lipBandPx: 12,              // UV band around the lips where lip fragments are drawn (the outline decides inside it); wide enough for an overlip
    overlipOpenReduce: 0.6,     // overlip / peak overdraw shrink by this share as the mouth opens (never over the teeth)
    lipCenterWidth: 0.18,       // lip-centre highlight: gaussian width, share of the mouth width
    refineMinContrast: 0.02,    // lip-vs-skin redness gap below which the lip/skin tests are off
    // Outline in screen space (10-25 close-ups: the UV spline warped per mesh triangle into kinks and
    // beak corners, and the 256 px UV redness band grew lumps). Drawn each frame from the landmarks.
    lipOutlinePx: 512,          // longest side of the outline crop texture
    lipOutlineSmooth: 0.5,      // Taubin smoothing of the landmark ring (corners and Cupid's bow fixed)
    // Open mouth: keep the hole at least this far into the mouth so the inner landmark (often on the teeth)
    // is not the paint edge. Upper bound still matches the measured wet line.
    innerInset: [0.12, 0.28],
    // Open mouth over the teeth (device 11-04: the inset above and the reflection rule painted the front teeth). Each off
    // = as before. Guard: along the inner line only, pixels that look like teeth or the dark mouth lose the paint.
    lipTeethGuard: true,
    teethBandPx: 2,             // guard band: the inset reach plus this, each side of the landmark inner line
    teethSat: [0.45, 0.7],      // teeth saturation (warm-lit teeth ~0.5; the redness test already keeps the lip)
    teethDark: 0.3,             // mouth darker than this share of the lip mean is not lip
    // Inner line from the camera: per inner point, how far lip-red reaches into the mouth (within innerInset[1]),
    // instead of the fixed inset. Falls back to the fixed inset where a ray found nothing.
    lipInnerMeasure: true,
    lipInnerEveryMs: 100,
    // Outer line pulled in where the camera sees the lip end before the landmarks (lipEdge rays, t < 1), never pushed
    // out (the 10-25 camera outline grew onto warm skin); at most this share of the lip thickness.
    lipEdgePull: true,
    lipEdgePullMax: 0.15,
    // Upper lip only (11-10 phone capture, camera looking up at the face: the top of the upper lip was left unpainted, the camera
    // edge sat up to ~0.5 lip thickness above the landmark line). Pushed out where the camera edge rays agree, never into a ray that
    // found no edge (t at the search cap = warm skin all the way), smoothed along the lip and capped. 0 = off (as before).
    lipEdgePushUp: 0.5,
    lipEdgePushValid: 1.55,     // a ray at or beyond this found no edge (search cap 1.6): ignored
    // 11-26 (user: the upper lip's Cupid's bow, sides and tips were left short of the applied lipstick). The worn-lipstick photo of
    // the same face, aligned onto the AR frame, reached 8-10 px (≈ 0.3 of the upper-lip thickness) above the paint at the bow and
    // 12-13 px past each mouth corner (mouth 190 px); the camera edge rays above stop at the redness midpoint, inside that line.
    // lipUpperGrow: every upper outer point (corners excluded) moved out by this share of the lip thickness there, on top of the
    // pull / push. lipCornerGrow: both mouth corners moved out along the mouth line by this share of the mouth width (their
    // neighbours by half). Rendered (close selfie, paint region read from a vivid test colour): IoU with the worn lipstick
    // 0.855 → 0.880, bow gap 7-10 px → 1-3 px, corner gap 13-15 px → 3-4 px; the sloped sides now sit 4-8 px above it
    // (0.3 / 0.4 overshot more: IoU 0.858 / 0.818). One face only; not yet seen on a phone. 0 / 0 = as before.
    // 11-26 (user: 0.2 / 0.05 spills too far) halved to the midpoint of before and after; this midpoint was not re-measured.
    // 11-26 (user: 0.1 still spills past the lip line, the bow included; below 0.15 / 0.1 everywhere): one value per upper
    // point j = 1..9 (185, 40, 39, 37, 0, 267, 269, 270, 409). Bow and centre 0.05, beside the bow 0.03, sloped sides and
    // next to the corners 0 (at 0.2 the sides were 4-8 px over the worn lipstick, at 0 already within -3..+4 px).
    lipDarkRatio: [0.5, 0.3],   // look lipDarkLift: bare lip / skin linear luminance where the lift starts and is full (12-01: a normal bare lip measured 0.52, a dark one 0.29)
    lipUpperGrow: [0, 0, 0.03, 0.05, 0.05, 0.05, 0.03, 0, 0],
    lipUpperGrowStart: 0.1,     // every upper point when a face is first found; each settles to lipUpperGrow (below)
    lipUpperGrowSettleS: 1.5,   // seconds to settle where the camera edge rays around that point are confident (4x elsewhere)
    // 12-01 (user: in the look AR the lip reflection stayed put when the head moved; the product shine follows the light). The
    // look's wet band (applicationProfile.lipGloss) moves over the lower lip the way a highlight on a round lip does: opposite to
    // the mouth's turn from the pose it had when the face was found (that pose keeps the tuned spot). Lip-local units (band
    // half width / lip depth) per unit of mouth-normal change, capped, smoothed per frame.
    lookGlossFollow: { x: 0.9, y: 0.6, max: [0.45, 0.2], smooth: 0.3, baseFrames: 15 },
    lipCornerGrow: 0.025,
    // On-lip colour (onLipAlbedo below): k = how much of the product's hue, kL = how much of its lightness against the bare
    // lip, dark = film darkening. null = the hex as before.
    // alpha = share of the product colour over the bare lip (translucent coat), dark = film darkening (1 = none).
    // 11-26 headless, cheek-relative Lab gap to the worn photos (matte / velvet / glossy): hex as before 26.5 / 17.9 / 19.9,
    // alpha 0.35 12.5 / 10.2 / 11.5, 0.5 16.2 / 11.8 / 13.6, 0.65 19.6 / 13.6 / 15.4. 0.4: the product colour still reads.
    // Still lighter than every worn photo (L* +3..+15), so the film darkens too. With two more worn products of the same face
    // (10 에이쁘 블러 틴 팟 피칸버터 #8E463F, 12 힌스 로 글로우 젤 틴트 시나몬 #A66050; the team's photos, 11-26), gap
    // matte / velvet / glossy / 10 / 12: alpha 0.4 dark 1 14.2 / 10.6 / 12.4 / - / -, alpha 0.4 dark 0.72 7.7 / 8.7 / 10.1 /
    // 5.5 / 7.3 (0.35/0.8, 0.35/0.7 and 0.45/0.65 all within 0.1 of it on average; 0.72 spreads the L* error most evenly).
    onLip: { alpha: 0.4, dark: 0.72 },
    // Lip form (10-25 "직접 바른 느낌", user request): each lip is a rounded body built from this
    // person's outline (upper and lower lip apart, split at the inner line). Its normal shades the
    // paint (Lambert under the estimated light) and places each finish's GGX highlight, so a gloss
    // shines on the lower-lip centre and upper-lip ridge and a matte stays dull. The 10-25 edge band
    // darkening read as a drawn liner on thin, open lips.
    lipForm: true,
    formReach: 0.45,            // form blur radius as a share of this lip's thickness
    formFieldPx: 160,           // longest side of the blurred form field
    formTilt: 1.0,              // max tilt of the form normal at the lip line (≈ 45°)
    lipVolume: 0.3,             // share of the form's Lambert falloff applied to the paint (was 0.6; 11-02: the camera already carries the lip's own shading, the added form shade read as a dark band along the lower lip)
    seamPx: 0.12,               // closed mouth: seam split width as a share of the lip thickness
    glossMax: [0.04, 0.65],     // form highlight peak: matte → glossy (by (1 - roughness)³; satin ≈ 0.2). Was 0.85: survey 11-02, glossy lips read as plastic (white streak on the lower lip); 0.45 -> 0.65 on 11-26 (user: glossy needs more shine and reflection)
    glossGain: 3.0,             // highlight peak = glossMax × skin luminance × this (light sources ≫ skin)
    frontGloss: 0.6,            // share of the peak from the always-present frontal source (screen, room)
    // Flat selfie: the camera has no specular, so keepHl adds nothing and gloss looked like matte
    // (device 10-25). Boost the *form* highlight (already approved 10-25), not a UV sticker.
    // × smoothness² so matte stays dull. When the camera already has a highlight, this is ~1.
    // 11-02: 1.2 → 0.6. Off (0) made a gloss look matte again on a flat selfie (the 10-25 device case), so half of the boost stays.
    glossFlat: 0.6,
    // Gloss shape (11-02 round 2). A gloss that reads as a layer on top has a flat-topped patch (the lobe saturates), is near white and
    // warm-tinted, is added on top (so it washes the colour), spreads over the whole lip and follows the estimated light and exposure.
    // Measured on the 7 glossy pairs (the gloss layer = render minus the same render with the gloss off): highlight area 20.8% -> 16.8%
    // of the lip, peak +22.6 -> +15.3 L*, flat-topped share 27% -> 17%, colour kept (chroma x0.79 -> x0.94), 70% -> 79% on the lip centre.
    // lipSheen 0.25 -> 0.35 and wideGloss 0.3 -> 0.4 put back a broad, faint wet sheen (no hot spot) that the smaller peak had taken
    // away: lip colour dE median 4.03 -> 3.97 against the real photos.
    // A screen blend (glossTone[2]) was tried and is off: it adds most to the dark channels of a saturated lip, so it whitens more (x0.70).
    glossShape: [0.9, 0.7, 0.5, 0.5],  // [lobe width: how far above its start the highlight reaches full (0.35 = flat top, 0.7+ = a peak),
                                  //  focus on the lip centre 0..1, follow of the skin exposure 0..1, follow of the estimated light direction 0..1]
    glossTone: [0.15, 0.6, 0],    // [whiteness of the soft falloff around the peak 0..1 (1 = white all over), light colour made neutral 0..1,
                                  //  screen blend 0..1 (0 = added, 1 = screen: stops at white, keeps the colour)]
    lightSize: [0.35, 0.6],      // light size (roughness units): the source's sharp reflection, the glow around it
    wideGloss: 0.40,             // glow peak relative to the sharp reflection
    // Lip detail normal (11-03, user decision: the lip's own texture has to show in the shine). This person's wrinkles, read live
    // from the camera with the 4 neighbours that already give the local mean (no extra samples), tilt the form normal: brightness
    // relative to the local mean is taken as height (ridges light, creases dark). Nothing is drawn or stored. Off: on 5 still faces
    // the tilt (±1.5, ±4) did not make the shine follow the lip's lines (correlation inside the shine −0.06…0.13); glossCavity did.
    lipDetail: 0,                // 0 = off (form normal only)
    lipDetailTilt: 4.0,          // tilt per unit of relative brightness step across 3 px (saturates at 45°)
    lipDetailNoise: [1.5, 3.0],  // relative step below camera grain × first is ignored, full above grain × second
    lipDetailGrainMin: 0.01,     // grain floor for those thresholds (a clean still image measures ~0)
    lipDetailMouthPx: [70, 120], // mouth width (px) over which it fades in; on a smaller mouth the wrinkles are under a pixel
    // A narrow crease hides its floor from the light (brightness-as-height left a ridge top and a crease floor both untilted, lit
    // alike): the gloss and sheen are scaled by (camera / 3 px surround)^this, so they brighten on the lip's ridges and dim in its
    // creases. 5 still faces, 2 vs 0: correlation of the shine with the bare lip's lines inside the shine gloss −0.05 → 0.41,
    // satin 0.03 → 0.62; lip-core mean colour ΔE2000 ≤ 0.15. 0 = off.
    glossCavity: 2,
    // 11-10 environment reflection for smooth finishes (user reference photo: thin horizontal light-bar streaks broken by the
    // lip's lines). glossEnv 0 = the previous round blob; soft = bar edge softness; lines = vertical lip lines across the mouth;
    // lineCut = how much of the reflection a crease removes. Off by default (11-10 user decision after comparing on the phone: lightMatch ON + gloss env OFF); the HUD button 'gloss env' turns it on
    // (0 and GLOSS_ENV_ON) to compare with the old round blob on the phone.
    // Lip oil / balm layer (11-10, user: reflection and texture natural and soft): soft knee on the added shine, how much of the sharp
    // hot spot stays, how much the broad glow grows, and a lighter crease cut than a regular gloss (2).
    careKnee: 0.3, careSharpOil: 0.6, careSharpBalm: 0.45, careWideOil: 1.4, careWideBalm: 1.8, careCavity: 1,
    glossEnv: 0, glossEnvSoft: 0.15, lipLineCount: 30, lipLineCut: 1,
    wideDetail: 0,              // share of the detail normal in the broad glow and sheen (satin's look); 0 = smooth form only (needs lipDetail)
    // Unresolved vertical lip lines spread the reflection across the mouth: the GGX lobes get a larger roughness along the mouth
    // axis than across it (area kept: αx = α(1 + k), αy = α / (1 + k)). 0 = isotropic. Off: 0.6 on top of wideDetail 0.5 lowered
    // the shine-follows-lines correlation (gloss 0.08 → 0.06, satin 0.19 → 0.13) and moved a matte's mean colour most (ΔE 0.56).
    glossAniso: 0,
    grainMax: 0.2,              // cap on the measured relative camera grain
    blurMax: 4,                 // cap on the measured camera blur (px): sets grain size and mask edge softness
    lipGlint: 1.5,              // glints on lip ridges (absolute), scaled by (1 - roughness)²
    glintThreshold: 0.04,       // fine detail below this share of the lip mean (camera noise) never glints
    diffuseCap: 1.3,            // camera brightness above this × lip mean counts as highlight, not color
    specFill: 0.7,              // floor on light-dir mix so PBR sheen never fully turns off
    creaseGain: 1.0,            // scale on material detail (how much of the camera's wrinkle contrast stays)
    paperWhite: 0.85,           // reflectance of the swatch paper: tint transmittance² = product color / this
    ratioMax: 4.0,              // cap on layered/bare reflectance per channel (bright paint on dark lips)
    lumGainMax: 1.15,           // estimated chip hex may not make the lip brighter than bare × this
    creaseCover: 0.15,          // matte pigment collects in creases (+), gloss thins on ridges (−)
    // Lip contrast match (11-13, plan C of Desktop/lip_ABC, user-approved). Paint lifts the lip, and the same light/dark ratio
    // then reads deeper in L*: the seam where the lips meet went from L* 11.0 deep (bare) to 15–16 under every finish and read
    // as a drawn line. Pixels darker than their reference are lifted only by the part deeper than on the bare lip, so the gap
    // keeps the bare lip's own depth and is never filled. Seam reference = lips on both sides, lipSeamRefK × mean lip thickness
    // across the mouth; elsewhere the 3 px mean (MATERIALS shadeMatch). 0 = off.
    lipSeamMatch: 1.0,
    lipSeamRefK: 0.25,
    // Matte specular mask (11-13, user): [reflection strength, extra on ridges, local-contrast scale]. The mask is built from the camera's own
    // lip luminance as a LOCAL contrast (this pixel vs its 3 px surround), so a wrinkle (darker than its surround) gets no reflection and a ridge
    // keeps / gains a soft powder reflection; a lip that is dark as a whole (upper-lip shade) is not suppressed. Only roughness > 0.8 (matte).
    // final = base + specular x mask. 0 = off.
    // 11-23 finish plan D (user): ridge extra 0.6 -> 0.2. With the form highlight it lit every ridge 1.6x and read as frost on a
    // matte (phone capture); only roughness > 0.8 uses it, i.e. matte alone.
    matteSpecMask: [0.05, 0.2, 0.10],
    // Product-colour Overlay layer (plan C, adaptive: Soft Light on dark pixels), share = MATERIALS overlay × cov. On by the
    // user's decision (11-13): plan C had it on; it raises chroma (velvet 50.6 -> 58.4 headless), accepted (AR_SPEC ΔC is a note).
    lipOverlay: true,
    mouthClosedGap: 0.06,       // inner-lip gap / mouth width below which the mouth hole is painted
    // Teeth (11-03): on a slightly open mouth the landmark inner line can lie on the teeth (a still face: upper and lower inner
    // points 0–4 px apart, page gap 0.050 of the width, while ~9 px of teeth show), so the outline painted them red. Within
    // teethReach × the mean lip thickness of the inner line (or inside it), a patch whose 4 neighbours at 1.5 px are together
    // far less red than this person's bare lip, and bright, is left unpainted. A lip sparkle (1–2 px peak) or the seam of closed
    // lips (1–2 px line) has lip around it. Redness, not saturation: under warm light teeth are yellowish and as saturated as a
    // pale lip (0.39–0.47 vs lips 0.73–0.89), but their redness was 0.07–0.26 × the lip median and the lip's 10th percentile 0.46–0.73 ×.
    // 5 still faces, painted teeth off → on: 25% → 1%, 9% → 2%, 100% → 46% (the rest: upper teeth in the upper lip's red-tinted
    // shade); inner lip unpainted ≤ 1%. [0.6, 0.8] took that face to 14–23% but left 2–6% of the inner lip of a pale pink lip bare.
    teeth: 1,                   // 0 = off
    teethRed: [0.45, 0.65],     // neighbours' redness / bare-lip redness: teeth below the first, lip above the second
    // 11-04 (device, slightly open mouth): teeth in the upper lip's shade are darker than the lip, so "brighter than the lip"
    // kept them painted. Brightness now only keeps the dark mouth cavity out; redness decides.
    teethBright: [0.3, 0.5],    // neighbours' brightness / lip mean: below the first the dark mouth (painted as before)
    teethFirm: [0.2, 0.6],      // a half-sure teeth pixel was half painted (pink teeth): rescale so a likely one is left bare
    teethReach: 0.5,
    lipRayOutlier: 0.2,         // a lip-edge ray this far (share of lip) from its neighbours' median is skipped
    hlLocal: 1.15,              // camera highlight must exceed the local 3px mean by this (a peak, not a lit area)
    hlSat: [0.3, 0.55],         // ...and be desaturated: lip color saturation ~0.6, specular ~0.2
    hlBlown: 2.2,               // or be this × lip mean (a wide reflection has no local peak in its middle)
    // 11-03: the lip's small wet sparkles along its lines are reflections too, though few reach diffuseCap × the lip mean or the
    // absolute hlSat test. Left in the color they turned into brighter red, lost in a saturated paint (5 still faces: a gloss kept
    // 24% of them, the most lined lip 1%). With this share, a spot above its surround (hlLocal) and whiter than its neighbours is a
    // reflection whatever its height; hlKeep still decides by finish how much of it stays on top of the paint. 0 = before 11-03.
    hlSparkle: 1,
    opaqueShadeGamma: 0.85,     // large-scale brightness swing kept under fully opaque paint (1 = all, 0 = flat sticker). Was 0.6; 0.85 keeps more of the camera's shading and keeps colour ΔE within 4 after the gloss cut
    lowReach: 0.35,             // radius of the large-scale lip brightness, share of the lip thickness
    lipSpecMax: 0.26,           // cap on the added clear-coat highlight (tinted, lower-centre only); 0.18 -> 0.26 on 11-26 with glossMax
    lipSheen: 0.35,             // broad clear-coat sheen × (1 - roughness)²; coarse mesh normals miss the narrow peak
    hlKeep: [0.15, 1.0],        // camera highlight kept under the paint: matte → glossy (by 1 - roughness); never amplified
    blushFeatherPx: 28,
    // Highlighter and contour (10-25, user request): product color on fixed UV regions only, like
    // blush. Intensity 0 leaves the image untouched; no shape change (AR_SPEC 1-2, 1-3).
    hlFeatherPx: 18,
    contourFeatherPx: 22,
    faceEdgeFadePx: 28,         // contour / highlighter fade-out width inside the face outline (UV px)
    hlCoverage: 0.5,
    // 11-11 (user reference charts): the highlighter follows the face type: the regions it turns on and their shape and
    // direction (round: vertical forehead / chin; oblong: horizontal; square / heart: round forehead and the under-eye
    // triangle), drawn into mask 2 R. Off: the old fixed mask (and mask 3 for named areas).
    hlFaceLayout: true,
    // 11-11 (user: "the forehead highlighter is a white circle"). Cause (code): the highlight (1) mixed 35% toward the product
    // colour (a pale patch with the shape of the mask), (2) ADDED near-white light (product + 30% white, scaled by a broad GGX
    // lobe) inside that same mask, (3) added a 1-px white spark per ~1.5% of UV cells (480 cells/unit = about one video pixel
    // at phone size: single white dots), and nothing looked at how bright the skin already was.
    // hlNatural on: the camera pixel is lifted in proportion to itself (its own colour and texture stay, never a white add), with
    // headroom (bright skin / a bright room gets less, nothing clips), a faint product tint, a soft lobe sheen in the pixel's own
    // colour, round soft glints instead of 1-px dots, and the forehead stays off hair and bangs (skin mask). Off = the old look.
    hlNatural: true,
    hlLift: 0.45,               // brightening of a pixel at full mask (x the mask, which peaks around 0.15 at the default strength)
    hlHeadroom: [0.72, 0.93],   // the pixel's display brightness (0..1): full lift below the first, none at the second (nothing blows out)
    hlRelief: [1.1, 1.8],       // pixel brightness / the face's mean: above the first the lift fades (up to 60% less at the second: a bright room)
    hlTint: 0.10,               // share of the product colour's hue mixed in (0 = the lift keeps the skin colour exactly)
    hlGloss: 0.45,              // soft lobe sheen, in the pixel's own colour (x lobe x mask)
    hlGlintScale: 170,          // glint cells per UV unit (about 2.5 video px at phone size; was 480 = 1 px dots)
    hlGlintDensity: 0.965,      // share of cells without a glint
    hlGlint: 0.35,              // glint strength (x pixel colour, never white)
    // 11-11 (user: "too faint to see; keep the light end of the slider as it is now, make the dark end as strong as the older look"):
    // natural mode maps the slider to this range of the old linear strength (0.5 = the faint look of the first natural build, 1.1 = about
    // the old composite's default strength, whose peak was ~1.6x the faint one). Slider 0 stays off (untouched pixels, AR_SPEC 1-2);
    // it ramps in over the first 5% so the first step does not jump.
    hlSlider: [0.5, 1.1],
    hlForeheadSkin: [0.45, 0.8], // forehead only: face-skin probability below the first = no highlight (bangs, hair), full above
    contourCoverage: 0.8,
    // Face-fit placement (11-04, plan step 1). Off: highlighter and shading keep today's fixed UV shape, pixel for pixel.
    // On: the style template named by geometry.hlStyle / contourStyle is drawn, with length and width nudged by this
    // person's measured face ratios. Position only; no shape change of the face (AR_SPEC 1-3).
    faceFit: true,              // identical to off until a style is picked (no hlStyle / contourStyle = default layers)
    // 11-06 (user: "personalized within 3 s or keep the default"): the shading is drawn from the first tracked frame; this analysis only
    // refines it. With the shading on, the skin segmenter runs every ~120 ms and the page drops to ~8-15 fps, so the old 24 frontal frames
    // took 2-5 s or more. The landmarks themselves are averaged (centred and scaled by the face width) and the features are computed
    // once: averaging per-frame features keeps the noise bias of the angles (offline jitter test, 1 px: 8 averaged landmark frames keep
    // the noise-free top class 72% vs 63% for 8 and 62% for 24 averaged features).
    faceFitFrames: 10,          // frontal frames averaged before the measurement is frozen
    faceFitYaw: [0.85, 1.18],   // nose-to-left-cheek over nose-to-right-cheek distance accepted as frontal
    faceFitRollDeg: 10,         // head roll accepted as frontal (same gate as the offline fit)
    faceFitDeadlineMs: 2000,    // from the first measured frame: after this, finish with what there is (at least faceFitMinFrames)
    faceFitMinFrames: 4,
    faceFitYawLoose: [0.75, 1.33], // after the deadline with too few frontal frames: wider pose gate (outside the fitted data range)
    faceFitRollLooseDeg: 15,
    faceFitGiveUpMs: 3000,      // no result by then: status 'fallback' (the default shading stays), the analysis keeps retrying quietly
    // Default -> personalized shading: built in slices (jobBudgetMs per frame) and mixed over contourFadeMs on the GPU (stepped repaints
    // on a device with fewer than 9 texture units).
    // 11-06 (device: nothing showed): the shading is the default one (jawline + nose) unless these are switched on. Both stay off until
    // they have been measured on a phone (CPU 4x throttled in the headless check is a floor, not a phone).
    shadePersonalize: false,    // face-shape analysis, status messages and the default -> personalized transition
    cheekHollow: false,         // the soft hollow under the cheekbone (never seen on a device yet)
    jobBudgetMs: 4,
    contourFadeMs: 450,
    // Face shape (11-06): standardise + softmax of 8 landmark features, fitted offline on 3816 frontal photos of a Roboflow face-shape set
    // (research/face_shape/RESULTS.md: test accuracy 0.61, top-2 0.86; labels are subjective). Numbers only, the same as
    // research/face_shape/model.json (a test compares them). The result is shown as a name, never as a probability.
    faceShapeModel: {"classes":["round","square","oblong","heart","oval"],"features":["faceLong","cheekWide","foreheadW","jawEarW","chinW","jawAngle","jawCurve","chinAngle"],"mean":[1.20543,1.24502,0.84773,0.95218,0.22551,164.68174,0.25651,160.11759],"std":[0.06576,0.03559,0.03253,0.01554,0.00868,2.01147,0.0168,1.15891],"W":[[-2.1166,1.4686,0.19,1.1422,0.337,-0.8474,-0.2016,-0.3215],[-1.2095,-0.7381,0.6794,0.4241,-0.4102,-0.8209,-0.5715,0.4463],[3.048,-0.7666,-1.0887,-1.1375,0.2199,0.6361,0.1643,0.2482],[0.1487,-0.2028,0.4767,-0.1455,-0.1601,0.8346,0.4826,-0.1809],[0.1294,0.2389,-0.2574,-0.2833,0.0134,0.1976,0.1262,-0.192]],"b":[0.1137,-0.8464,-0.8428,0.6111,0.9644]},
    // Volume (11-04, plan step 2). Off: flat masks, pixel-identical. On: the shading deepens where the surface turns
    // away and the highlighter strengthens where it faces the camera / light. Light direction counts only as far as
    // the estimate is trusted (uLightConf); it over-reads side light, so it is blended in, never relied on.
    hlContourVolume: false,
    volumeGain: [0.6, 0.5],     // contour deepening, highlighter strengthening (share of the product's own strength)
    volumeLight: 0.7,           // how much of the facing term may come from the light direction at full confidence
    faceFitRefs: { cheekWide: 1.2, faceLong: 1.35 }, // heuristic neutral ratios (not validated on a dataset)
    // Two-tone shadow (10-26 gal look): the second color fades in at the outer corner and along the
    // lower lash line; each eye's masks come from its own lid landmarks.
    shadow2Coverage: 0.8,
    shadow2Feather: 14,
    // 11-17 layered product shadow (not video looks): one product is built up like a brush does it. A sheer wash over
    // the lid (lighter at the inner corner), the same pigment packed again at the outer V and the crease, and a light
    // shade can lift the lid (powder) instead of only darkening it (multiply). The hex is never changed (1-1).
    shadowDepthSelf: 0.55,     // (v9: 0.45 -> 0.55) packed second pass of the same colour at the outer V / crease (x intensity)
    shadowInnerSheer: 0.55,     // wash strength at the inner corner relative to the outer half
    shadowLift: 0.75,           // max share of the lifting powder for shades lighter than the lid
    // 11-17 v6: eye-only makeup draws the face mesh through a scissor around the eyes and brows (padding as a share of
    // the eye-and-brow box width / height), so the shader does not run over the whole face.
    eyeScissor: true,
    eyeScissorPad: [0.12, 0.45],
    // 12-02 (PERF-AR-01): lip zones alone, the same box around the outer lip line (share of the lip box width / height).
    lipScissor: true,
    lipScissorPad: [0.25, 0.6],
    powderTint: 0.4,            // blush / contour: share that tints the skin (translucent) instead of covering it
    faceSheen: 0.5,             // finish sheen on blush / shadow / highlighter: peak × skin luminance, by smoothness
    // Eyeliner and mascara: drawn in screen space each frame from the lid landmarks (thin lines
    // must follow the lid exactly; a UV line warps per mesh triangle).
    eyeCanvasPx: 768,
    eyeCanvasScale: 2,          // eye canvas texels per video pixel (11-06: 1 px lash strands were stretched and soft on the phone screen)
    // Lid fit: the liner is placed on the lash line the camera shows, per eye and per frame, as offsets from the
    // MediaPipe lid points in eye widths. No per-person table: every number is a share of that eye's width.
    lidFit: {
      // 11-07 /ar-debug (liner and lashes floated above the eye, phone captures): the MediaPipe upper lid points sit on
      // the eye's top edge (phone HUD and the user's frontal capture: cyan points on the edge), but the fit lifted the line
      // above them: prior +0.02 when no edge is read, and up to +0.05 when the strongest "dark below, bright above" edge
      // was a lid fold or the shadow's edge (user capture: d +0.03, skin gap between the line and the eye). The line now
      // stays on the points unless the camera shows the lash line, and may rise only a little.
      d0: 0,                    // upper line: offset used where the camera shows no edge (the lid points are on the edge)
      // 12-01 (user: lashes float above the lid, phone capture with glasses): a lid fold or a rim glint read as the edge
      // could lift the line by 1.5 %; it may now rise 0.5 % at most.
      lo: -0.04, hi: 0.005,     // upper offset range (was -0.01 .. 0.05, then -0.04 .. 0.015)
      lowD0: 0.005, lowLo: -0.01, lowHi: 0.03, lowTrust: 0.6, // lower line: same idea, downward, trusted less
      span: 0.06,               // profile read this far each side of a lid point
      samples: 17, tangent: 0.03, // profile samples and the tangent spread averaged per sample
      minDrop: 0.08, fullDrop: 0.30, // edge step over 4 samples (share of the local brightness) mapped to confidence 0..1
      priorWeight: 0.5,         // weight of d0 against the neighbours' measurements
      minEyePx: 40,             // below this eye width the camera read is off
      blinkGap: 0.12,           // lid gap / eye width below which the read is off (eyes closing)
      faceZ: 0.35,              // eye normal z below which the read is off (turned head)
      minCutoff: 1.0, beta: 5, dCutoff: 1.0, // One Euro on the offsets (eye-width units)
      staleS: 0.5,              // no read for this long: restart from the first new value
      holdS: 4,                 // read switched off (head turned, small eye): keep the last measured line this long instead of the prior
      cropPx: 128,              // crop width read per eye
    },
    linerLowerThickness: 0.03,  // lower liner band, share of the eye width (geometry.linerLowerThickness)
    liner: { length: 0.18, angle: 15, thickness: 0.09 }, // defaults: wing length / eye width, degrees, outer thickness / eye width
    linerInnerThin: 0.3,        // inner-corner thickness as a share of the outer thickness
    // Mascara lashes (11-07 /ar-debug, user: "a black comb, not a mascara lash"; target = sparse wispy natural mascara
    // lash). Fewer, thinner strands that taper to nothing and fade toward the tip, a soft C curl, a faint lash line.
    lashCount: 14,              // mascara strands per upper lid (was 32: the comb)
    lashLength: 0.145,          // longest strand, share of the eye width (front view foreshortens lashes)
    lashWidth: 0.009,           // strand ROOT width, share of the eye width; tapers to 0 at the tip (was 0.018 with round caps)
    // 11-11 /ar-debug (user: "the six looks' lashes all look the same"): at phone distance (eye ~70 px) the share above gave a
    // 0.6-0.8 px root that faded to the tip, so no look's lashes showed and only the liners differed (headless at that size:
    // a mascara-only look darkened 4 pixels by 30/255). Root width never goes under this many video pixels; a close-up
    // (eye 138 px: 1.2-2.5 px roots) is unchanged.
    lashMinPx: 1.3,
    lashTipFade: 0.45,          // strand darkness lost from root to tip (root darker, tip lighter)
    lashClump: 0.06,            // tip pull toward the 3-strand group (was 0.18: strands read as one black patch)
    lashLineWidth: 0.016,       // lash line at the roots, share of the eye width (was 0.035 at full strength: a thick band)
    lashLineAlpha: 0.6,
    lowerLash: 0.3,             // lower lashes: length share of the upper
    lowerLashAlpha: 0.35,       // (unused since v2: see lower)
    lower: { length: 0.3, width: 0.75, alpha: 0.7, inset: 0.004, rootStage: 0.08 }, // length: the looks' lowerLen (1-3) multiplies it
    lashTotal: 28,              // upper strands per eye a density-1 look aims for (clusters fill up to it) // 11-16 v2 lower lashes, own settings: length share of the upper, root width multiple, opacity, root inset (eye widths)
    // 12-01 (user: lashes float above the lid): the straight root stage stood 22 % of the strand above the line before the
    // curl, a raised band. Seen from the front a lash base is foreshortened, so it is short; the curl and length are kept.
    lashRootStage: 0.12,        // share of a strand drawn as the short dark root stage before the curl (was 0.22)
    lashZoneCurl: [-12, 14, 36],  // extra outward tip curl in degrees: inner, middle, outer zone
    lashCore: 0.92,             // coverage of a strand's core (the look coverage applies to its faint parts only)       // lower lashes stay barely there (was 0.5)
    // Attached lashes: eye-width share per mm. 11-06: 0.0125 made a 10 mm bunch as long as the mascara-lengthened natural
    // strands (0.125 vs 0.119 eye widths, Karina look), so the bunches vanished among them. 0.018 puts them ~1.5x past.
    falseLashMm: 0.018,
    falseLashWidth: 1.2,        // bunch root width, multiple of lashWidth (11-07: 1.7 read as thick spikes)
    // 11-16 (user: lashes and liner should sit on the eye, keep the volume, soften the edges). Every value is a share of
    // the eye width unless noted; 0 switches the item off.
    lashRootInset: 0.006,       // strand roots start this far inside the fitted lash line (no skin strip between lash and eye)
    // 12-01 (user: lashes float above the lid; phone eye ~70 px made 0.006 a 0.4 px inset). Upper strands start inside the
    // eye opening by zone (inner, middle, outer; eye widths, eased between), the way a curled lash seen from the front
    // crosses the top of the iris, capped so they never reach the pupil: at most lashRootInsetMax and this share of the
    // local lid gap (a closing eye pulls them back onto the line).
    lashRootInsetZone: [0.014, 0.026, 0.018],
    lashRootInsetMax: 0.03,
    lashRootInsetGap: 0.2,
    lashCloseTurn: [0.1, 0.4],  // eye openness where closing upper lashes have turned fully down / still point fully up
    lashCloseMinLen: 0.35,      // shortest share of a lash's length while it passes the camera
    lashBackLayer: 0.6,         // back-row strands between the main ones: 0.75x width, 0.85x length, this share of the darkness (x1.5 shader gain: paler than the main strands)
    lashRootHold: 0.3,         // share of the strand length that keeps full darkness from the root before it fades
    lashRootBand: 0.35,         // darkness of the soft shadow band under the lash roots (the lashes grow from a dense line)
    linerRootInset: 0.015,      // liner lower edge sits this far inside the fitted line (closes the gap to the lash roots)
    linerShade: 0.4,            // share of the camera shading the liner ink follows (0 = flat ink)
    lashGloss: 0.18,            // lash glint: share of the room light added along the curl of each strand (R of the brow canvas)
    lowerLineAlpha: 0.2,        // soft shade line along the fitted lower lid line under the lower lashes
    linerEdgeSoft: [1.0, 0.5],  // liner edge softness in eye-canvas texels: [lash side, lid side]; core stays opaque
    shadowFeatherPx: 10,
    blushSize: [0.17, 0.11],    // ellipse radii relative to the UV face width
    appleScale: 0.8,            // the face-point blush (placement / size / softness set) is this much smaller than the baked default
    shadowCrease: 0.6,          // how far toward the brow the shadow reaches (0..1)
    blushCoverage: 0.6,         // coverage = intensity × this
    // Foundation (10-29): the zone intensity is the coverage slider (0..1). It sets how strongly the layer is put on and
    // how much of it is opaque pigment (camera shading only, so redness and blotches are covered as far as the product
    // covers) versus a translucent film that lets the skin's own color through. No sheen, finish or brightening;
    // YouCam glowIntensity stays 0.
    foundCoverage: [0.3, 0.85],   // layer strength, sheer → full coverage
    foundOpaque: [0.15, 0.9],     // opaque pigment share, sheer → full coverage
    foundHair: [0.3, 0.55],       // brightness / mean skin brightness: below 0.3 no foundation (hair, brows), full above 0.55 — fallback if the segmenter is off
    foundSegEveryMs: 120,         // face-skin mask while foundation is on (~8/s, so a forehead uncovered by lifted bangs fills in quickly)
    // 11-08 phone HUD: one segmentation call stood the frame still for 108 ms and ran 2-3 times a second (22-32% of the time),
    // so fps fell from 16 to 11-12 once the mask was ready. A face that has not moved and a scene that has not changed give
    // the same mask: those frames wait foundSegStillMs. A moving face or a changing scene (a hand coming in) keeps the pace.
    foundSegStillMs: 1500,
    browSegEveryMs: 400,          // 11-17: mask refresh when only the brow (fringe guard) needs it
    eyeSegEveryMs: 400,           // 11-17 v6: occlusion mask refresh with eye zones only (was 120 ms at >= 20 fps); 12-02: any colour makeup without foundation / contour
    lightStillMs: 1500,           // scene / light estimate re-read gap while the face and the scene are still (else lightEveryMs)
    sceneStillDiff: 2.5,          // mean |luma change| (0..255) between two scene samples below which the scene counts as still
    faceStillSpeed: 0.05,         // face centre speed (share of the frame per second) below which the face counts as still
    foundSegEveryLowFpsMs: 400,   // under segmentMinFps the mask still refreshes this often (it used to stop, freezing the hairline)
    foundSegMix: 0.15,            // keep this share of the previous mask when hair appears (bangs falling back: drop the paint fast)
    foundSegMixRise: 0.12,        // keep little of the previous mask when skin is newly visible
    // 11-11 phone (fps 16, so a new mask every 400 ms while moving): the skin mask is a screen texture, so on a turning head the
    // foundation's forehead / temple edge, the jaw shading and the hand / hair cut-outs trailed the face. On: each face vertex
    // also carries where it was on screen when the mask was made, and the mask is read there, so the mask moves with the face.
    foundSegWarp: true,
    foundEdgeFadePx: 90,          // foundation-only outline fade (UV px, box blur ~ this wide); the contour fade stays at faceEdgeFadePx
    foundEdgeLo: 0.5,             // blurred outline value that still gets 0 foundation (0.5 = the mesh outline itself: the product is 0 exactly where the mesh ends)
    foundCapLen: 2.2,             // forehead cap above the mesh (which stops mid-forehead): height × (brow centre 9 → mesh top 10); 1.2 ended below the hairline on a high forehead (horizontal seam)
    // Jawline shading (11-05 /ar-debug): one UV ribbon (JAW_RIBBON). The skin mask cuts hair / neck / background, but it is a few
    // frames old: on a jaw side that the fresh mask saw fully uncovered, the paint keeps this floor so a lagging mask edge does
    // not punch skin-coloured gaps into the band. 0 = mask only.
    jawLowerFloor: 0.9,
    jawSkirt: 0.06,               // skirt past the mesh jaw outline, share of the face width (234–454); the skin mask cuts it. 0 = off
    contourDebug: false,          // dev only: paint the final shading alpha magenta (mesh ribbon after all gates)
    foundCapFade: 0.6,            // cap share that is full; it fades to 0 above this (fallback when the skin mask is off: brightness gate only)
    foundCapFadeMasked: 0.9,      // same, while the skin mask is on: the mask cuts hair / background, so only the last tenth of the cap fades
    foundEdgeHi: 0.98,            // ... and the value that gets full foundation (smoothstep between: no visible rim)
    foundSkinProb: [0.35, 0.75],  // selfie-multiclass face-skin probability: below no foundation (hair, bangs), full above
    foundTone: [0.18, 0.35],      // chromaticity distance to this face's skin colour: full foundation below, none above (orange / brown bangs the mask missed). Chromaticity only: brightness gates cut highlights into blotches
    // Lower face (11-02, clip of a moving head): the skin mask is a screen-space texture refreshed every 120 ms (400 ms under 20 fps),
    // so on a moving head its edge lagged the face and left a bare strip along the cheek (up to 19% of the lower face at 400 ms). Below
    // the eyes hair and background are rare, so there the paint follows the landmark outline at once and the mask only clips it while a
    // hand or hair covers the lower face (cover below). Above the eyes (bangs) the mask keeps gating as before.
    foundLowerFloor: 0.9,         // lower-face paint kept whatever the (possibly stale) mask says, while nothing covers the lower face
    foundLowerV: [0.50, 0.58],    // atlas v (up = forehead; eyes 0.62, nose tip 0.45): fully lower face below the first, not at all above the second
    foundOccCover: [0.6, 0.85],   // share of cheek / chin landmarks the mask calls skin: floor off below the first, fully on above the second
    // Color makeup over a hand / cup / hair on the eyes (11-04). Off = the paint sits on the mesh even when those
    // cover the region (previous behaviour). The forehead / bangs path for foundation is unchanged.
    makeupOcclusion: true,
    occCover: [0.6, 0.85],        // share of region landmarks that are still face skin: gate 0 below the first, 1 (no clip) above the second
    occGlide: 0.35,               // EMA of the gate; 1 would snap the paint off in one mask frame
    zoomMin: 1,                   // 1x = captured FOV; smaller would letterbox empty sensor
    zoomMax: 4,                   // digital crop of the 720-cap frame; tracking softens past this
    foundShadeMax: 1.2,           // camera highlights may brighten the pigment this much at most (was 1.6 via powder: a glow)
    lightDisplaySec: 0.6,         // light color / exposure / skin brightness glide to each new estimate (no 0.5 s steps)
    // Light direction / strength / confidence glide every frame too (off: the shader gets the 0.5 s estimate as it is).
    // A new fit more than lightDirSnapDeg away from the estimate replaces it at once instead of the 0.35 EMA.
    // 11-19 on: off, the direction-driven terms (pearl flash, lip gloss, highlighter sheen) stepped every 0.5 s sample
    // (11-03 glide_sim: largest change per frame 10.4 deg off -> 2.3 deg on; a 15 deg step settles 2.50 -> 2.93 s).
    lightDirGlide: true,
    lightDirSec: 0.4,
    lightDirSnapDeg: 25,
    // Huber IRLS for the normal→brightness fit instead of dropping the worst 20% once (off: the old fit).
    lightRobust: false,
    lightHuberC: 1.345,
    lightIrlsIters: 4,
    // With lightRobust, confidence is the larger of the R² map and |b|/a mapped over lightConfRel: |b|/a does not fall
    // on dark skin, R² does.
    lightConfRel: [0.3, 0.6],
    // 'sh9': skin brightness ≈ ambient + max(b·n, 0) with shadowed samples on the ambient only, and its 9-term spherical
    // harmonics irradiance (Ramamoorthi & Hanrahan 2001) for the lip volume; the gloss size follows how directional the
    // light is. 'linear': brightness ≈ a + b·n as before.
    lightModel: 'linear',
    lightShIters: 6,            // lit-set refits
    lightShMinSamples: 60,      // fewer samples, or a condition number above lightShMaxCond: the linear fit this time
    lightShMaxCond: 1e5,
    // With 'sh9': the lip volume from the SH9 irradiance instead of the Lambert ratio, and the gloss light size × (1 ± spread)
    // by how directional the light is. Both off: on the 20 Kaggle pairs the SH volume cut L* spread wins 11 → 7 and the size
    // changed nothing measurable (research/light_eval/results/stage4_kaggle.json).
    lightShVolume: false,
    lightShSizeSpread: 0,
    skinToneEveryMs: 1500,        // skin tone numbers sent to the app for the shade suggestion
    browCoverage: 1.0,           // EYEBROW_PRESET.baseOpacity. Landmark ring only; no parsing/GAN.
    shadowCoverage: 1.0,        // unused for lid paint; opacity comes from SHADOW_FINISHES
    skinRefLum: 0.34,           // assumed skin reflectance (linear Y) for exposure scaling
    exposureRange: [0.2, 1.6],
    specMax: 0.85,
    flakeDensity: 0.985,        // share of UV cells without a shimmer flake
    flakeScale: 700,            // UV cells per unit for flakes (matte has none)
    flakeScaleShimmer: 480,     // highlighter / lip shimmer cells
    shimmerScale: 520,          // YouCam shimmer: high-frequency sand, not clumps
    glitterScale: 600,          // same fine sand as shimmer, slightly finer cells
    // Lid shimmer / glitter (11-04). The old cells (shimmerScale / glitterScale) are under a pixel on a phone selfie (eye
    // ~0.1 UV wide, ~100 px), so grains came and went with every small move. On: fewer, larger cells still fixed to the
    // face; grain radius from the eye's size on screen (never under lidMinGrainPx); glitter is its own sharp flash
    // toward a fixed virtual light (not the 0.5 s light estimate, which made all of it blink at once); both fade out
    // while the eye closes. Off: the old grains.
    lidSparkle: true,
    lidShimmerScale: 260,       // UV cells per unit
    lidGlitterScale: 130,
    lidGlitterDensity: 0.45,    // share of glitter cells holding a particle (SHADOW_FINISHES.glitter.sparkleDensity is the old one)
    lidGrainRad: [0.2, 0.2],    // grain radius, share of the cell: shimmer, glitter
    lidMinGrainPx: 0.9,         // grain radius never under this on screen
    lidShimmerBase: 0.45,       // shimmer grain level (the old grains used 1)
    lidSheen: 0.6,              // broad pearl sheen under the grains, both finishes
    lidGlitterPower: 48,        // flash sharpness (shimmer stays at 6)
    lidGlitterGain: 2.5,
    lidGlitterBase: 0.35,       // particle visible without a flash, share of the shimmer grain level
    lidOpenGap: [0.08, 0.18],   // lid gap / eye width: sparkle off below, full above
    shimmerFlake: 0.9,
    lightEveryMs: 500,
    segmentEveryMs: 2000,       // background segmentation (light color) is heavier: run less often
    segmentMinFps: 20,          // and skip it while the frame rate is low
    // 12-02 (PERF-AR-01): which delegate the selfie segmenter tries first (the other is the fallback). Galaxy Z Flip6, one
    // call: GPU 117-160 ms, CPU 580 ms.
    segDelegate: 'GPU',
    faceDelegate: 'GPU',          // 12-02 (PERF-AR-01): same for the face landmarker (Flip6 detect: GPU 32-38 ms, CPU 62-64 ms)
    faceWorker: true,             // 12-02 (PERF-AR-01): face landmarker in a worker (see FACE_WORKER_SRC); off = main thread
    faceWorkerInitMs: 20000,      // give up on the worker (main-thread detection) if its model is not ready by then
    segWorker: true,              // 12-02 (PERF-AR-01): the selfie segmenter in a second worker while the face worker runs
    // Flip6: on the GPU that worker took 380-620 ms a call and slowed the face worker 27 → 40 ms (one GPU); on the CPU it
    // leaves the GPU to the face and the page never waits for it.
    segWorkerDelegate: 'CPU',
    segWorkerEveryMs: 1500,       // occlusion-only mask pace on the CPU worker (from one call's start to the next)
    // Video-look skin finish (skinEven / skinWide / clean, 8 camera taps each) is quality-first (user, 11-17): it stays on
    // in full and only backs off when the page is close to unusable (AR_SPEC look-mode budget: below 10 fps drop extras).
    // fps === 0 (first second) keeps full quality.
    lookSkinMinFps: 10,
    lookSkinHardFps: 7,
    lookSkinSoft: 0.5,          // skinEven / skinClean scale while lookSkinHardFps ≤ fps < lookSkinMinFps
    eyeCanvasScaleLow: 1,       // eye canvas texels/video-px under lookSkinMinFps (full scale above)
    lightSmoothing: 0.35,
    // White balance unlocked (iPhone WebView refuses the lock): the camera keeps re-balancing, so the light color
    // estimate runs more often and follows faster, keeping the painted lip in step with the bare lip.
    segmentEveryMsAuto: 1000,
    lightSmoothingAuto: 0.6,
    // Lock white balance once a face is tracked and the background color has settled (two estimates that agree),
    // not before this many ms; past the deadline it locks anyway.
    wbLockMinMs: 2000,
    wbLockMaxMs: 6000,
    wbStableDelta: 0.03,
    lightColorClamp: [0.75, 1.3],
    bgMinFraction: 0.15,        // Gray World needs this share of background pixels
    bgMaxChroma: 1.6,           // max/min channel ratio above which the background is "one color"
    // Gray-Edge mixed into the Gray World light color (off: Gray World only). Weight [normal background, one-color or
    // small background]; with it on, the one-color check runs on the mixed color. Not measured offline (no segmenter
    // there): check the HUD on a device before shipping it on.
    // 11-19 on at a fixed 0.75 (Gray-Edge: van de Weijer et al. 2007; the mix weight is ours). Test split (LaPa, painted
    // walls): p90 estimate shift 37.8 deg (Gray World) -> 34.0 deg, warm / cool tracking p90 3.5 -> 2.2 deg; 1.0 was a
    // little better in both splits (docs/AR_ENV_THRESHOLDS.md 4). The old switching mix [0.25, 0.75] flipped under a warm light.
    // 11-19 step 6-1a (user): keep the last TRUSTED light colour (background big enough and not one colour, confidence > 0.5) at full
    // strength while the estimate cannot be trusted (a painted wall, a close face), instead of fading the correction to none. Dropped
    // at once when the skin colour jumps (the light changed: snap), and keepMs after the face was lost. Colour-wall test (LaPa 52,
    // research/env_eval/step6_sim.py): shader colour error 0.16-0.17 -> 0 for red / blue walls (green / beige walls that pass the
    // trust test stay 0.26-0.31). The estimate itself (light.color / colorConf, env conditions, light_hint) is unchanged.
    lightTrustHold: true, lightTrustKeepMs: 10000,
    lightColorEdge: true,
    lightColorEdgeMix: [0.75, 0.75],
    clipLin: 0.92,              // linear value treated as blown out
    darkLum: 0.02,
    lightConfR2: [0.1, 0.4],    // R² of the normal→brightness fit mapped to confidence 0..1
    // Light by matching candidate lights with cast shadows (matchLight) instead of the straight-line fit. Off = old fit.
    // On since 11-04 (user decision after the phone check). Research use; a commercial release needs a patent review (US 11,030,798).
    lightMatch: true,
    lightMatchGrid: 48,         // face height grid cells along the longer side (cast-shadow test)
    lightMatchMaxVerts: 160,    // skin vertices used (evenly spaced); cost grows with this
    lightMatchSpread: 0.02,     // R² gap over which a runner-up candidate's weight in the blend falls by e
    lightChangeDelta: 6,        // CIE76 on mean skin Lab: above this, Gray World snaps (no smoothing)
    blownFaceFraction: 0.15,    // share of in-frame skin verts blown out → "light too strong"
    // 11-19 environment state (envEvaluate): [enter, exit] thresholds per condition, a condition switches on after holding
    // its enter test enterMs and off after holding its exit test exitMs. Baseline v1 (kept as is). What backs each value
    // (outside research / VISHUE test split / inherited / assumption) and its measured rates: docs/AR_ENV_THRESHOLDS.md
    // (fixed split, logs in research/data/env_eval_runs/2026-11-19). The first 11-19 numbers were in-sample and their logs
    // were lost; they are not quoted here any more.
    env: {
      enterMs: 1500, exitMs: 1000, unevenEnterMs: 3000, readyEvals: 3,
      // Low light: the whole frame is dark, or the skin noise is high once its shot-noise share of the skin brightness
      // is taken out (grain x sqrt(skin), after the signal-dependent noise model of Foi et al. 2008), so a darker skin
      // tone is not read as a dark room. Test split: normal-light false alarms dark / fair / light skin 0 / 0 / 0 %.
      // v2 (11-19 decision 2-b): page grain read at 0.64 of offline (same-frame headless check, 0.60-0.68; decision A kept
      // the page scale), so the offline candidate frame 0.03 / grainN 0.02 / grain 0.1 (select split: every skin tone's
      // normal-light false alarms <= 2 %) becomes 0.03 / 0.0128 / 0.064 here. v1 (0.025 / 0.011 / 0.045) acted as offline
      // ~0.017 / ~0.07 and false-alarmed on dark skin 6.7 % vs fair 0.8 % (select split). Test split for v2: false alarms
      // dark / fair / light 0 / 0 / 0 %, LaPa 2.5 %; recall dark room 97.5 / 87.5 / 97.5 %, auto-exposed dark room
      // 100 / 72.5 / 97.5 % (fair skin shows less noise in the same dim light). Exits keep v1's enter:exit proportions
      // (an assumption). docs/AR_ENV_THRESHOLDS.md 4-2. The phone's own ratio: HUD 'env' line grain (3 decimals).
      dark: { frameLum: [0.03, 0.04], grainN: [0.0128, 0.0093], grain: [0.064, 0.051] },
      // Backlight: a fixed bg/face ratio misread normally lit dark skin before a bright wall as backlit far more often
      // than lighter skin (auto exposure also differs by skin tone, Borek et al. 2024). So: relative to this session's own
      // settled reference (face at most half as bright while bg/face doubled, bright background), plus an absolute rule
      // only for an extremely dark face. Test split: 0 % false alarms for all three skin tones, recall 34-75 %.
      backlight: { faceDrop: [0.5, 0.65], ratioRise: [2.0, 1.5], bgLum: 0.5, absFace: 0.04, absRatio: 8, refEvals: 4 },
      // Left / right skin brightness: only a strong split, held 3 s, on a near-frontal face. Test split: this measure did
      // not tell synthetic side light from normal photos (report 4); keep as an assumption until it is redesigned.
      uneven: [2.5, 2.0], unevenMaxYaw: 20,
      // Colour light from the unclamped Gray-Edge background estimate: test split warm recall LaPa 70 %, but ~0 % when the
      // face fills the frame (background under bgMin). A red wall reads r/b > 2 too but its green share is low, so warm / cool need a neutral
      // green share. Strong colours outside that (painted walls) go to 'estimating' through colorConf instead.
      warm: [2.0, 1.8], cool: [0.7, 0.78], gmRange: [0.8, 1.2], bgMin: 0.15,
      blown: [0.15, 0.08],
      // Turn: the landmark yaw reads the Face Landmarker matrix yaw x1.09-1.10 (select / test split, r 0.997), pitch
      // x1.08-1.11 with a -3.1 deg offset (added back below). 38 / 32 here ~ 35 / 30 deg; the 35 / 30 targets are assumed.
      turnDeg: [38, 30], pitchDeg: [32, 26], pitchOffset: 3.1,
      motion: { speed: [0.6, 0.3] },   // face centre speed, share of the frame per second
      tooClose: [0.62, 0.55],   // outer eye-corner distance / frame width
      tooFar: [26, 32],         // eye width in canvas px (the lid fit needs ~40 px; below ~26 lid paint thins out)
      estimating: [0.5, 0.65],  // colorConf (the old light_hint 'low')
      lightChanged: { exposure: 0.12, color: 0.05 },
      // 11-19 plan step 3-a: after the page changes a camera setting (white-balance lock), the colour and exposure jump is
      // the camera's, not the room's. For this long the colour / light-change conditions cannot switch on, the backlight
      // reference is collected again and the light estimate snaps to the next sample. 1.5 s = the enter dwell (assumption).
      camSettleMs: 1500,
      // 3-c: from the change until 1 s after the hold, the light colour is re-read every 500 ms (not the locked 2 s), so
      // neither a sample taken while the camera was still settling nor a real light change right after it sticks.
      // research/env_eval/headless/sim_cam_settle.mjs (test split 200): colour error after the lock 1 s / 2 s / 2.5 s
      // blip 0.080 / 0.091 / 0.101 (3-a 0.195 / 0.117 / 0.142), a real warm lamp 0.5 s later 0.077 (3-a 0.234).
      camResampleMs: 500, camResampleTailMs: 1000,
      // 5-d (11-19, user: R3): makeup exposure follows how much darker the skin got than this session's settled reference,
      // not skin / 0.34 alone (that reads a dark skin tone as dim light and the 0.2 floor then left the makeup 2-4x brighter
      // than the skin in a dark room). The reference is the skin brightness while the scene is clearly not dark (dark exit
      // tests), not blown out and the light estimate is not moving (a reference taken too HIGH would darken the makeup in
      // normal light; one taken too low only leaves today's behaviour, so backlight and the other flags do not block it);
      // it follows a brighter room at once-ish (0.15 per 0.5 s) and a dimmer one slowly (0.02, about 25 s). It is kept for
      // keepMs when the face is lost (a new person after a longer gap). Without a reference (start-up, a start in the
      // dark) the old formula runs. floor = lowest share of the reference.
      // research/env_eval/results/step5b_r3_render_2026-11-19.json: normal light unchanged (dE <= 0.2); very dark skin, light
      // x0.2 / x0.1: makeup-to-skin brightness 1.96-2.57 / 2.58-3.95 -> 1.01-1.27 / 1.03-1.50.
      expRef: { follow: [0.15, 0.02], nearFrac: 0.75, floor: 0.02, keepMs: 10000 },
    },
  };
  // roughness/specular/flake: PBR_DEMO_SPEC 5 starting values, then detail/specular nudged
  // toward finish medians in research/data/reference/lip_texture/lip_texture.sqlite (Pexels/Unsplash
  // direction of change vs. bare lips — not a1 or colour ground truth; 6-15 still owns measured a1).
  // a1: share of the lip covered by one swipe; translucent: 0 = paint over, 1 = tint like a filter;
  // detail: how much of the camera's wrinkle contrast stays under the paint (1 = all of it).
  // Lip shading itself is never a material value: it is the real camera shading (layering, 6-5-3).
  // 11-13 plan C (Desktop/lip_ABC): shadeMatch = surface contrast match strength (TUNING.lipSeamMatch is the seam's), opacity =
  // final share of the lip change over the camera (sheer 0.75: the see-through finish came out more saturated than matte),
  // overlay = Overlay layer strength (only with TUNING.lipOverlay). detail lowered on velvet/cream/satin (plan C wrinkle smoothing).
  const MATERIALS = {
    // 11-23 finish plan D (user, phone captures: frost on a matte, a band along the upper lip on satin / glossy; 5 faces headless,
    // research/makeup_gen/finish_candidates.py). glossScale scales the form highlight, rimTilt the upper lip's upward rim tilt for
    // the shine only; both 1 when absent. matte: shine area 45 -> 6 % of the lip, mean lift +2.0 -> +0.9 L* (with matteSpecMask
    // ridge 0.2). glossy (rimTilt only; cavity stays 1.2 by the user's 11-15 order, a thick clear gloss shows the lines least):
    // band 26 -> 14 %, peak 12.9 -> 10.0 L*, shine follows the lines 0.19 -> 0.28. satin: band 22 -> 12 %, peak 9.3 -> 8.3 L*.
    // 11-26 (user: match the worn photos; TUNING.onLip). matte glossScale 0.3 -> 0.1 and velvet 0.1 / overlay 0.35 -> 0: the worn
    // matte / velvet lower lip had no shine at all (bright share 0 %), the AR 3-5 %; velvet's Overlay pushed b* +4 over the photo.
    // onLipSat: extra chroma of the on-lip colour (a wet film reads more saturated).
    // 11-26 later (user: the three finishes looked alike; the matte must show the lip lines more than the velvet, the glossy more
    // shine and reflection). Texture apart: matte detail 1.15 -> 1.6 and no form shine, velvet detail 0.75 -> 0.3 (smoothed; cavity
    // kept by the 11-15 order), glossy glossScale 0.3 -> 1.6 with TUNING glossMax 0.45 -> 0.65 and lipSpecMax 0.18 -> 0.26.
    // Optional per finish on-lip values: onLipAlpha / onLipDark (over TUNING.onLip), onLipSat.
    matte:   { roughness: 0.90, specular: 0.35, flake: 0, a1: 0.72, translucent: 0.0, detail: 1.6, shadeMatch: 0.5, opacity: 0.97, overlay: 0, cavity: 2, glossScale: 0 },   // overlay off (user, 11-13)
    velvet:  { roughness: 0.75, specular: 0.45, flake: 0, a1: 0.66, translucent: 0.0, detail: 0.3, shadeMatch: 0.6, opacity: 0.97, overlay: 0, cavity: 2.5, glossScale: 0.1 },
    cream:   { roughness: 0.55, specular: 0.60, flake: 0, a1: 0.58, translucent: 0.12, detail: 0.90, shadeMatch: 0.5, opacity: 0.97, overlay: 0.30, cavity: 2 },
    satin:   { roughness: 0.42, specular: 0.85, flake: 0, a1: 0.50, translucent: 0.12, detail: 1.05, shadeMatch: 0.5, opacity: 0.96, overlay: 0.20, cavity: 2.3, rimTilt: 0.3 },
    sheer:   { roughness: 0.32, specular: 0.90, flake: 0, a1: 0.38, translucent: 0.8, detail: 1.05, shadeMatch: 0.3, opacity: 0.75, overlay: 0.15, cavity: 2.2 },
    // 11-23 GC (user): translucent 0.28 -> 0, overlay 0.20 -> 0.10. Target: FPMT (Pattern Recognition 2026) run on the AR's bare
    // frame with the worn photo as reference (research/makeup_gen/COMPARE_LOCAL.md, fpmt_gap.py): the bare lip's yellow no longer
    // shows through the film (03 Bare Grape #A26263 0.35: lip dE00 to the target 3.56 -> 2.28, b* 15.7 -> 13.3), a red glossy
    // stops glowing (#B0283A 0.65 vs its hex 7.66 -> 4.87, chroma 62 -> 46 vs hex 59.5). One face, one worn photo; headless only.
    // 11-26: glossScale 0.3 (worn glossy lower lip: bright share 0.6 %, AR 16 % -> 8.5 %), onLipSat 0.3 (worn: a* +7 over bare);
    // later the same day back to glossScale 1 with onLipSat 0.5 and onLipK 0.45 / onLipDark 0.82 so glossy reads apart (above).
    glossy:  { roughness: 0.16, specular: 1.15, flake: 0, a1: 0.46, translucent: 0.0, detail: 0.95, shadeMatch: 0.4, opacity: 0.95, overlay: 0.10, cavity: 1.2, rimTilt: 0.3, glossScale: 1.6 },
    shimmer: { roughness: 0.38, specular: 0.90, flake: 1, a1: 0.55, translucent: 0.12, detail: 1.10, shadeMatch: 0.5, opacity: 1.0, overlay: 0, cavity: 1.6 },
    // Lip oil / balm (11-10, user: 80~90% see-through, shine and the lip's lines kept, no sudden colour). Chosen by zone.care
    // (lib/lipCare.ts), not by texture. a1 is unused for them: lipCoverage gives the colour cover, the shine has its own.
    oil:     { roughness: 0.08, specular: 1.30, flake: 0, a1: 0.30, translucent: 1.0, detail: 1.0, shadeMatch: 0, opacity: 1.0, overlay: 0, cavity: 1 },
    balm:    { roughness: 0.35, specular: 0.75, flake: 0, a1: 0.30, translucent: 0.95, detail: 0.85, shadeMatch: 0, opacity: 1.0, overlay: 0, cavity: 1 },
  };
  const SHADOW_FINISHES = {
    matte:   { opacity: 0.7,  roughness: 1.0, sparkleDensity: 0.0, specular: 0.0 },
    shimmer: { opacity: 0.3,  roughness: 0.4, sparkleDensity: 0.35, specular: 0.4 },
    glitter: { opacity: 0.3,  roughness: 0.2, sparkleDensity: 0.75, specular: 0.95 },
    glossy:  { opacity: 0.25, roughness: 0.05, sparkleDensity: 0.0, specular: 0.9 },
    // 11-17: satin = a soft broad silk sheen, no particles; metallic = dense fine pearl and a wide sheen tinted by the shade.
    satin:   { opacity: 0.55, roughness: 0.55, sparkleDensity: 0.0, specular: 0.45 },
    metallic: { opacity: 0.6, roughness: 0.3, sparkleDensity: 0.2, specular: 1.0, metal: 1 },
  };
  // 11-19 v9 (user: deeper shadow colour; on glitter the colour did not show): product AR coverage per finish (video
  // looks keep SHADOW_FINISHES.opacity). Pearl finishes were the sheerest (0.3), so they rise the most. Hex unchanged.
  const SHADOW_PRODUCT_OPACITY = { matte: 0.95, satin: 0.85, metallic: 0.85, shimmer: 0.65, glitter: 0.9, glossy: 0.5 };
  function shadowOpacity(zone, f) {
    if (!zone || zone.applicationProfile) return f.opacity;
    const id = Object.keys(SHADOW_FINISHES).find((k) => SHADOW_FINISHES[k] === f);
    return SHADOW_PRODUCT_OPACITY[id] != null ? SHADOW_PRODUCT_OPACITY[id] : f.opacity;
  }
  // 11-17 v3 product lid finish (video looks keep the older path). Each finish has its own shader path (mode) and a
  // 0..100 row, mapped in pearlUniforms(): density, size (particle size distribution centre), brightness (how much a
  // grain lifts the colour under it), sparkle (flash strength and sharpness), specular / specWidth (broad sheen strength
  // and lobe width), roughness, micro (camera-relief normal strength), texture (overlay of the camera relief over the
  // colour), crease (extra hold on the darker side of that relief), edge (fade at the lid edge), spread (relief radius:
  // fine skin grain .. broad folds), shape (0 round grains .. 100 mixed angular flakes), orientation (facet tilt spread).
  const SHADOW_PEARL = {
    matte:    { density: 0,  size: 0,  brightness: 0,  sparkle: 0,  specular: 0,  specWidth: 50, roughness: 100, micro: 0,  texture: 70, crease: 80, edge: 50, spread: 30, shape: 0,   orientation: 0 },
    satin:    { density: 0,  size: 0,  brightness: 0,  sparkle: 0,  specular: 55, specWidth: 75, roughness: 55,  micro: 45, texture: 60, crease: 70, edge: 60, spread: 60, shape: 0,   orientation: 0 },
    shimmer:  { density: 70, size: 25, brightness: 45, sparkle: 35, specular: 25, specWidth: 55, roughness: 40,  micro: 45, texture: 50, crease: 60, edge: 55, spread: 40, shape: 0,   orientation: 45 },
    metallic: { density: 35, size: 15, brightness: 25, sparkle: 25, specular: 95, specWidth: 40, roughness: 28,  micro: 60, texture: 35, crease: 50, edge: 55, spread: 50, shape: 0,   orientation: 60 },
    glitter:  { density: 70, size: 80, brightness: 70, sparkle: 85, specular: 15, specWidth: 30, roughness: 30,  micro: 35, texture: 45, crease: 55, edge: 45, spread: 30, shape: 100, orientation: 90 },
    glossy:   { density: 0,  size: 0,  brightness: 0,  sparkle: 0,  specular: 85, specWidth: 40, roughness: 6,   micro: 85, texture: 55, crease: 55, edge: 60, spread: 90, shape: 0,   orientation: 0 },
  };
  const SHADOW_MODE = { matte: 0, satin: 1, shimmer: 2, metallic: 3, glitter: 4, glossy: 5 };
  // 11-17 v6/v7 Voronoi pearl per finish (like a Voronoi texture node). cell: grid multiple of the finish's base flake
  // scale (higher = smaller grains); detail: extra octaves at twice the frequency (0..2, fractional); rough: octave
  // weight mix(0.5, 1, rough)^n and the flash width; density: share of cells holding a grain; fill: 0 round dot at the
  // cell point .. 1 the cell as a flat flake; gap: flake gap to the cell border; dot: dot radius (fill 0); sharp: flash
  // sharpness at rough 0; irid: thin-film iridescence; body: how much a grain lifts the colour under it; flash: flash
  // gain; sizeVar: random cell weight (size spread); edge: edge width px; micro: micro-shimmer dust layer; star: glint
  // (4-ray star on a flashing flake); center: lid-centre reflection. 11-17 v7: metallic is a glitter whose product name
  // says metal (lib/shadowFinishes glitterTraitsOf); glitter flakes no longer tile the lid (gap 0.18, density 0.55).
  const SHADOW_VORO = {
    shimmer:  { cell: 0.85, detail: 1.0, rough: 0.55, density: 0.75, fill: 0, gap: 0.0,  dot: 0.28, sharp: 24, irid: 0.1,  body: 0.45, flash: 1.2, sizeVar: 0.2, edge: 0.7, micro: 0.5, star: 0.0, center: 0.5 },
    metallic: { cell: 0.75, detail: 1.5, rough: 0.3,  density: 1.0,  fill: 1, gap: 0.05, dot: 0.4,  sharp: 40, irid: 0.1,  body: 0.9,  flash: 3.0, sizeVar: 0.2, edge: 0.5, micro: 0.8, star: 0.5, center: 1.0 },
    glitter:  { cell: 2.0,  detail: 1.0, rough: 0.2,  density: 0.75, fill: 1, gap: 0.14, dot: 0.4,  sharp: 50, irid: 0.35, body: 0.6,  flash: 5.5, sizeVar: 0.3, edge: 0.5, micro: 0.8, star: 1.0, center: 0.8, largeCell: 1.0 },
  };
  // 11-19 v8 (user: smaller glitter grains, more of them than shimmer): glitter cell 1.0 -> 2.0 (about half the grain
  // size, a bit finer than shimmer), density 0.65 -> 0.75 (freq^2 x density ~1.4x shimmer), sharp 70 -> 50 (more grains
  // flash at once). Sequin-size products keep the v7 cell (largeCell) so their flakes stay big.
  // 11-17 v7 (user: keep the pearl as on the phone captures, no sliders): [grain size, detail, roughness] as the v6
  // sliders read on those captures (0.5 = the table value). Glitter (not shown on a capture) takes the metallic size.
  const VORO_FIXED = { shimmer: [0.27, 0.45, 0.32], metallic: [0.27, 0.86, 0.22], glitter: [0.27, 0.6, 0.25] };
  const VORO_LARGE_SIZE = 0.75;   // sequin-size product (name: spangle, parts, chunky...): bigger grains + hexagon flakes
  function voroUniforms(id, particle) {
    const v = SHADOW_VORO[id];
    if (!v) return null;
    const p = particle || {};
    const f = VORO_FIXED[id] || [0.5, 0.5, 0.5];
    const size = p.large ? VORO_LARGE_SIZE : f[0];
    return {
      a: [(p.large && v.largeCell ? v.largeCell : v.cell) * Math.pow(2, (0.5 - size) * 2), clamp(v.detail + (f[1] - 0.5) * 2, 0, 2), clamp01(v.rough + (f[2] - 0.5)), v.density],
      b: [v.fill, v.gap, v.sharp, p.holo ? 0.65 : v.irid],
      c: [v.body, p.large ? 0.65 * v.flash : v.flash, v.sizeVar, v.dot],
      d: [v.micro, v.star, p.large ? 1 : 0, v.center],
      edge: v.edge,
    };
  }
  function pearlUniforms(id) {
    const p = SHADOW_PEARL[id] || SHADOW_PEARL.matte;
    const q = (k) => clamp(p[k], 0, 100) / 100;
    return {
      // density, particle radius factor, grain lift, flash strength
      a: [q('density'), 0.5 + 1.2 * q('size'), q('brightness'), 3.0 * q('sparkle')],
      // flash sharpness, sheen strength, sheen lobe roughness (width), surface roughness
      b: [8 + 120 * q('sparkle') * q('sparkle'), q('specular'), 0.05 + 0.75 * q('specWidth'), 0.08 + 0.92 * q('roughness')],
      // micro-normal strength, relief radius px, overlay strength, edge feather (lid mask units)
      c: [2.5 * q('micro'), 1.5 + 3.0 * q('spread'), q('texture'), 0.15 + 0.45 * q('edge')],
      // facet tilt spread, shape variety, crease hold, mode
      d: [0.3 + 1.2 * q('orientation'), q('shape'), q('crease'), SHADOW_MODE[id] == null ? 0 : SHADOW_MODE[id]],
    };
  }
  // Video-fit overrides affect only explicitly profiled products. Without an
  // override, retain the original material object and exact coverage value.
  // Product lip finishes (lib/productLipFinishes.ts) may also set glossScale / rimTilt / overlay / opacity / cavity / shadeMatch.
  const MATERIAL_PROFILE_RANGES = {
    a1: [0, 1], translucent: [0, 1], detail: [0, 2], roughness: [0.02, 1], specular: [0, 2],
    glossScale: [0, 2], rimTilt: [0, 2], overlay: [0, 1], opacity: [0, 1], cavity: [0.5, 4], shadeMatch: [0, 1],
  };
  const SHADOW_PROFILE_RANGES = { opacity: [0, 1], roughness: [0.02, 1], sparkleDensity: [0, 1], specular: [0, 2] };
  function applyProfileValues(base, overrides, ranges) {
    if (!overrides || typeof overrides !== 'object') return base;
    let result = null;
    for (const key of Object.keys(ranges)) {
      const value = overrides[key];
      if (typeof value !== 'number' || !Number.isFinite(value)) continue;
      if (!result) result = Object.assign({}, base);
      result[key] = clamp(value, ranges[key][0], ranges[key][1]);
    }
    return result || base;
  }
  // Video look finish values (applicationProfile.softLight / glow / skin); absent or invalid = 0, the product render.
  function profileGain(zone, key, max) {
    const value = zone && zone.applicationProfile && zone.applicationProfile[key];
    return typeof value === 'number' && Number.isFinite(value) ? clamp(value, 0, max) : 0;
  }
  function profileSkin(zone) {
    const skin = zone && zone.applicationProfile && zone.applicationProfile.skin;
    if (!skin || typeof skin !== 'object' || !/^#[0-9a-f]{6}$/i.test(String(skin.tint))) return null;
    const n = parseInt(skin.tint.slice(1), 16);
    return { tint: [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255], tone: clamp01(skin.tone), clean: clamp01(skin.clean) };
  }
  function profilePigment(zone, pigment, skin) {
    const gain = profileGain(zone, 'skinAdapt', 1);
    const start = zone && zone.applicationProfile && zone.applicationProfile.skinWarmth;
    if (gain <= 0.001 || typeof start !== 'number' || !Number.isFinite(start) || start < 0 || start > 1 ||
        !Array.isArray(skin) || skin.length !== 3 || !skin.every(v => typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= 1)) return pigment;
    const warmth = (skin[0] - skin[2]) / Math.max(1e-4, skin[0] + skin[1] + skin[2]);
    const t = clamp((warmth - start) / 0.18, 0, 1) * gain;
    if (t <= 0.001) return pigment;
    const corrected = [pigment[0] * (1 + 0.08*t), pigment[1] * (1 + 0.14*t), pigment[2] * (1 - 0.24*t)];
    const luminance = c => 0.2126*c[0] + 0.7152*c[1] + 0.0722*c[2];
    const scale = luminance(pigment) / Math.max(1e-4, luminance(corrected));
    return corrected.map(v => clamp01(v * scale));
  }
  // On-lip colour (11-26, user decision: the AR lip must look like the worn photos; the catalogue hex itself is unchanged).
  // A product's hex is the colour of the bullet / swatch. Worn on a lip it is a thin film over the bare lip: the three worn
  // photos (3CE 머머링 #DD7C6F, 페리페라 집에모카 #C7796C, 삐아 땅콩당 #CC8F8E) all came out darker than the bare lip (L* -2..-6
  // vs the cheek) and only a little redder, and almost alike (#8D5551 / #894E4D / #8B504E), while the AR, painting the hex
  // nearly opaque (cover ≈ 0.92), lifted the lip 13-20 L* and added b* +12. A first fix built the paint from a darkened bare lip
  // (gap to the photos 5-7) but made every product the same colour, which the user rejected; the paint is now a translucent coat
  // of the product over the bare lip (below), optional chroma boost MATERIALS onLipSat. Headless on one face (close selfie,
  // research/makeup_gen ar_zone_render.mjs), cheek-relative Lab gap to the worn photo (TUNING.onLip alpha 0.4, dark 0.72, the
  // 11-26 finish textures): matte 26.5 -> 7.7, velvet 17.9 -> 8.7, glossy 19.9 -> 10.1; 피칸버터 5.5, 시나몬 7.3.
  // Video looks (applicationProfile) and lip care keep their own colour. Not yet seen on a phone.
  function onLipAlbedo(zone, mat, pigment, bare) {
    const o = TUNING.onLip;
    if (!o || !zone || zone.care || zone.applicationProfile) return pigment;
    const L = (v) => 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2];
    if (!bare.every((v) => Number.isFinite(v) && v > 0)) return pigment;
    // 11-26 later (user: "the product colour goes on see-through, so it never comes up as strong as the hex: put it on
    // translucent" — the product's own coral / pink must stay, only thinner). The film model above made every product a darker
    // bare lip; now the paint is a translucent coat of the product over the bare lip: bare × (1 - alpha) + product × alpha,
    // × dark. Per finish MATERIALS onLipAlpha / onLipDark over the TUNING.onLip defaults.
    const pick = (key, def) => (mat && Number.isFinite(mat[key]) ? mat[key] : def);
    const alpha = clamp01(pick('onLipAlpha', o.alpha)), dark = pick('onLipDark', Number.isFinite(o.dark) ? o.dark : 1);
    let out = bare.map((v, c) => (v * (1 - alpha) + pigment[c] * alpha) * dark);
    const sat = mat && mat.onLipSat > 0 ? mat.onLipSat : 0;
    if (sat) {
      const l0 = Math.max(L(out), 1e-5);
      const q = out.map((v) => Math.pow(Math.max(v, 1e-5) / l0, 1 + sat));
      const lq = Math.max(L(q), 1e-5);
      out = q.map((v) => (v / lq) * l0);
    }
    return out.map(clamp01);
  }
  // Video look only: tint look pigment by the estimated scene light colour × exposure, then restore luminance so
  // coverage stays. gain 0 or neutral light (1,1,1)×exposure 1 returns the same array reference / equal values.
  function profileLightAdapt(zone, pigment, lightColor, exposure, conf) {
    const gain = profileGain(zone, 'lightAdapt', 1);
    if (gain <= 0.001) return pigment;
    if (!Array.isArray(pigment) || pigment.length !== 3 || !pigment.every(v => typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= 1)) return pigment;
    if (!Array.isArray(lightColor) || lightColor.length !== 3 || !lightColor.every(v => typeof v === 'number' && Number.isFinite(v) && v >= 0)) return pigment;
    if (typeof exposure !== 'number' || !Number.isFinite(exposure) || exposure <= 0) return pigment;
    const w = clamp01(gain * (typeof conf === 'number' && Number.isFinite(conf) ? clamp01(conf) : 1));
    if (w <= 0.001) return pigment;
    const lit = [pigment[0] * lightColor[0] * exposure, pigment[1] * lightColor[1] * exposure, pigment[2] * lightColor[2] * exposure];
    const luminance = c => 0.2126*c[0] + 0.7152*c[1] + 0.0722*c[2];
    const scale = luminance(pigment) / Math.max(1e-4, luminance(lit));
    const adapted = [clamp01(lit[0] * scale), clamp01(lit[1] * scale), clamp01(lit[2] * scale)];
    if (w >= 0.999) return adapted;
    return [
      pigment[0] + w * (adapted[0] - pigment[0]),
      pigment[1] + w * (adapted[1] - pigment[1]),
      pigment[2] + w * (adapted[2] - pigment[2]),
    ];
  }
  function profileCoverage(zone, original) {
    const multiplier = zone && zone.applicationProfile && zone.applicationProfile.coverageMultiplier;
    if (typeof multiplier !== 'number' || !Number.isFinite(multiplier)) return original;
    return clamp01(original * clamp(multiplier, 0, 2));
  }
  // Video look lip only (applicationProfile.lipDarkLift 0..1, 12-01, user: the Karina lip read purple on a darker lip): the
  // multiple to add to the lip coverage when the wearer's measured bare lip is dark against the skin (linear luminance
  // ratio lip / skin: TUNING.lipDarkRatio[0] and above = 0, [1] and below = the full lift). Absent or unmeasured = 1.
  function lookLipDarkLift(zone, lipRgb, skinRgb) {
    const gain = profileGain(zone, 'lipDarkLift', 1);
    const ok = (v) => Array.isArray(v) && v.length === 3 && v.every((x) => Number.isFinite(x) && x > 0);
    if (gain <= 0.001 || !ok(lipRgb) || !ok(skinRgb)) return 1;
    const L = (v) => 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2];
    const [from, to] = TUNING.lipDarkRatio;
    return 1 + gain * clamp01((from - L(lipRgb) / L(skinRgb)) / (from - to));
  }
  // Brow: product hex on the person's landmark ring. Hair alpha is the camera, not a stock map.
  // Liner: every style is the same band + wing from the geometry numbers (lib/linerLooks.ts). The line is one
  // flat, fully opaque ink (10-29): no matte smudge ring, no gloss sheen, no camera shading, and nothing under it
  // (eyeshadow) shows through its core. Only the edge keeps a half-texel anti-alias.
  const EYELINER_DARK = {
    opacity: 1.0,       // core coverage at every intensity (intensity no longer fades the liner)
    minPx: 1.5,         // band never thinner than this many eye-canvas pixels, so it cannot fade below one texel
  };
  function smooth01(a, b, x) { const r = clamp01((x - a) / (b - a)); return r * r * (3 - 2 * r); }
  const EYEBROW_PRESET = {
    baseOpacity: 1.0,
    colorMixRatio: 1.0,
    roughness: 1.0,
    headDensity: 0.4,
    archDensity: 0.85,
    tailDensity: 0.9,
    hairOverlay: 0.0,
    hairShift: 0.9,              // 11-17 v3: share of the way a hair's light moves to (product brightness x its own grain)
    skinFloor: 0.85,             // local skin never below this share of the bare skin outside the brow (dense brows)
    hairEdge: 0.04,              // darkness vs the local skin where a pixel starts to count as hair
    headSoft: 0.55,              // colour share at the very head of the brow (rises to 1 by a quarter of its length)
    tailFade: 0.5,               // how much the colour thins out past the last tenth of the tail
    zoneSoft: 0.33,              // fade width of the brow ring, share of the brow height
    ringWiden: 0.4,              // brow ring stroke, share of the brow height (head and top hairs inside it)
    fringeGuard: 1.0,            // 11-17: 1 = no brow colour on segmenter "hair" that reaches down from the forehead (fringe)
    hairDepth: 1.0,              // 11-17: tinted hairs sit at the product's own brightness (0.85 made a dense brow a near-black band)
    hairFloor: 0.0,
    hardLight: 0.0,
    feather: 1.0,
    hairMix: 1.0,
    dropTowardEye: 0.55,
    extraDrop: 0.0,
    powder: 0.25,                // pencil/powder layer: translucent tint over skin and hair (never brightens)
    lift: 0.35,                  // brow-mascara layer: how far a dark hair moves toward a lighter product tone
    softness: 0.35,              // feather radius of the brow edge, share of the brow height
    // 11-17: bangs over the brow were tinted as brow hairs (paint floated on hair). Face-skin mask cuts clear hair;
    // without a mask, a dense dark neighbourhood (bang sheet) is cut the same way. Sparse brow hairs stay.
    bangSkin: [0.2, 0.55],
  };
  // A care product (oil / balm) covers only 10..20% with colour, times how much of its chip colour may show (zone.care.tint:
  // 0 for a packaging-colour chip, so the lip keeps its own colour). Its shine covers the whole lip: lipGlossCoverage.
  function lipCoverage(zone, mat) {
    // × 0.6: headless, a full-tint balm still moved a coral lip's chroma by 9.7 (a regular gloss: 7.7) at 16.5%.
    if (zone.care) return (0.10 + 0.10 * clamp01(zone.intensity)) * clamp01(zone.care.tint) * 0.6;
    const layers = Math.max(0.3, clamp01(zone.intensity) * TUNING.layersPerIntensity);
    return 1 - Math.pow(1 - mat.a1, layers);
  }
  function lipGlossCoverage(zone, mat) {
    return zone.care ? 0.6 + 0.4 * clamp01(zone.intensity) : lipCoverage(zone, mat);
  }
  // Keep the selected lip product, but bypass all lip shading at exactly zero intensity.
  function lipEffectEnabled(zone) { return !!zone && zone.intensity > 0; }

  const LIPS_OUTER = [61,185,40,39,37,0,267,269,270,409,291,375,321,405,314,17,84,181,91,146];
  const LIPS_INNER = [78,191,80,81,82,13,312,311,310,415,308,324,318,402,317,14,87,178,88,95];
  const EYES = [
    { lid: [33,246,161,160,159,158,157,173,133], brow: [46,53,52,65,55],
      contour: [33,7,163,144,145,153,154,155,133,173,157,158,159,160,161,246] },
    { lid: [263,466,388,387,386,385,384,398,362], brow: [276,283,282,295,285],
      contour: [263,249,390,373,374,380,381,382,362,398,384,385,386,387,388,466] },
  ];
  const BROWS = [70,63,105,66,107,55,65,52,53,46,300,293,334,296,336,285,295,282,283,276];
  const CHEEKS = [
    { inner: 50, outer: 116, low: 205 },
    { inner: 280, outer: 345, low: 425 },
  ];
  const FACE_EDGES = [234, 454];
  const N_MESH = 468;
  const N_LANDMARKS = 478;

  const video = document.getElementById('video');
  const glCanvas = document.getElementById('canvas');
  const hud = document.getElementById('hud');
  const lightBtn = document.getElementById('lightBtn');
  const envBtn = document.getElementById('envBtn');
  const GLOSS_ENV_ON = 1;
  const overlay = document.getElementById('overlay');
  const overlayCtx = overlay.getContext('2d');

  let makeup = { lip: null, blush: null, eyeshadow: null, eyeliner: null, mascara: null, highlighter: null, contour: null, brow: null, foundation: null };
  let pendingRender = null;
  let pendingRenderZone = 'lip';
  let pendingRestore = null;
  let commandRendererId = null;
  let lastRenderSeq = -1;
  let lastStateSeq = -1;
  let compare = false;
  let lookMode = false;
  let lookSceneDeferred = false;
  // Drawing guide (AR_SPEC 6-5-11): null, or { step, angle, length, style } from the app.
  let guide = null;
  let landmarker = null;
  let landmarkerDelegate = '-';
  // 12-02 (PERF-AR-01): with the face worker, the camera frame the worker found the face in (an ImageBitmap), drawn instead of
  // the live video so image and landmarks stay the same frame. null = draw the live video (main-thread detection).
  let frameSrc = null;
  let segmenter = null;
  let lastVideoTime = -1;
  let lastFaceAt = 0;
  let hasFace = false;
  let status = null;
  let renderer = null;

  // ── Messaging ────────────────────────────────────────────────────────
  function post(message) {
    const text = JSON.stringify(message);
    if (window.ReactNativeWebView) window.ReactNativeWebView.postMessage(text);
    else if (window.parent !== window) window.parent.postMessage(text, '*');
  }
  function setStatus(next, detail) {
    if (status === next) return;
    status = next;
    if (next !== 'tracking') clearPoseHint();
    post({ type: 'status', status: next, detail });
  }
  function handleMessage(raw) {
    let msg;
    try { msg = typeof raw === 'string' ? JSON.parse(raw) : raw; } catch (e) { return; }
    if (!msg || typeof msg !== 'object') return;
    const sequenced = (msg.type === 'makeup' || msg.type === 'render_command' || msg.type === 'restore_command') && Number.isSafeInteger(msg.stateSeq);
    if (sequenced && msg.stateSeq <= lastStateSeq) return;
    if (msg.type === 'makeup' && msg.makeup) {
      if (sequenced) lastStateSeq = msg.stateSeq;
      makeup = msg.makeup; pendingRender = null; pendingRestore = null;
    }
    if ((msg.type === 'render_command' || msg.type === 'restore_command') && typeof msg.commandId === 'string' && msg.commandId &&
        Number.isSafeInteger(msg.renderSeq) && msg.renderSeq >= 0 && typeof msg.rendererId === 'string' && msg.rendererId) {
      const restoring = msg.type === 'restore_command';
      if (restoring && (typeof msg.restoreId !== 'string' || !msg.restoreId)) return;
      if ((commandRendererId !== null && commandRendererId !== msg.rendererId) || msg.renderSeq <= lastRenderSeq) return;
      if (sequenced) lastStateSeq = msg.stateSeq;
      commandRendererId = msg.rendererId;
      lastRenderSeq = msg.renderSeq;
      pendingRender = null;
      pendingRestore = null;
      const zone = restoring || msg.zone === undefined ? 'lip' : msg.zone;
      const allowedZone = ['lip', 'blush', 'eyeshadow', 'eyeliner', 'highlighter', 'contour', 'brow', 'foundation'].includes(zone);
      const layer = msg.makeup && msg.makeup[zone];
      const validMakeup = msg.makeup && typeof msg.makeup === 'object';
      const validLayer = layer && Number.isFinite(layer.intensity) && layer.intensity >= 0 && layer.intensity <= 1;
      const result = { commandId: msg.commandId, renderSeq: msg.renderSeq, rendererId: msg.rendererId };
      if (restoring) result.restoreId = msg.restoreId;
      if (!validMakeup || !allowedZone || ((!restoring || layer) && !validLayer)) {
        post(Object.assign({ type: restoring ? 'restore_result' : 'render_result', status: 'failed' }, result));
      } else {
        makeup = msg.makeup;
        pendingRenderZone = zone;
        pendingRender = restoring ? null : result;
        pendingRestore = restoring ? result : null;
      }
    }
    if (msg.type === 'compare') compare = !!msg.value;
    if (msg.type === 'look_mode') { lookMode = msg.value === true; lookSceneDeferred = false; }
    if (msg.type === 'pose_enabled') { poseEnabled = msg.value === true; clearPoseHint(); }
    if (msg.type === 'preview') { /* capture already matches the phone screen; cover stays edge-to-edge */ }
    if (msg.type === 'guide') {
      guide = msg.guide && typeof msg.guide === 'object' ? msg.guide : null;
      if (!guide) overlayCtx.clearRect(0, 0, overlay.width, overlay.height);
    }
  }
  window.__kb = { receive: handleMessage };  window.addEventListener('message', (e) => handleMessage(e.data));
  document.addEventListener('message', (e) => handleMessage(e.data));

  // ── Color helpers (sRGB EOTF, AR_SPEC 6-5) ───────────────────────────
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function clamp01(v) { return clamp(Number(v) || 0, 0, 1); }
  function toLin(c) { return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4); }
  function hexToLinear(hex) {
    const h = String(hex || '').replace('#', '');
    const n = parseInt(h.length === 3 ? h.split('').map((c) => c + c).join('') : h, 16) || 0;
    return [toLin(((n >> 16) & 255) / 255), toLin(((n >> 8) & 255) / 255), toLin((n & 255) / 255)];
  }
  function lumOf(r, g, b) { return 0.2126 * r + 0.7152 * g + 0.0722 * b; }
  // Linear sRGB → CIE Lab (D65). CIE76 is enough here: the page has no ΔE2000, and the threshold is 6.
  function linToLab(rgb) {
    const x = (0.4124 * rgb[0] + 0.3576 * rgb[1] + 0.1805 * rgb[2]) / 0.95047;
    const y = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
    const z = (0.0193 * rgb[0] + 0.1192 * rgb[1] + 0.9505 * rgb[2]) / 1.08883;
    const f = (t) => (t > 0.008856 ? Math.cbrt(t) : 7.787 * t + 16 / 116);
    const fx = f(x), fy = f(y), fz = f(z);
    return [116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)];
  }
  function cie76(a, b) {
    return Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
  }

  // ── One Euro filter over all landmarks (no per-frame allocation) ─────
  const sx = new Float32Array(N_LANDMARKS);
  const sy = new Float32Array(N_LANDMARKS);
  const sz = new Float32Array(N_LANDMARKS);
  const dvx = new Float32Array(N_LANDMARKS);
  const dvy = new Float32Array(N_LANDMARKS);
  let filterReady = false;
  let filterT = 0, lastCx = 0, lastCy = 0;
  function euroAlpha(cutoff, dt) { const tau = 1 / (2 * Math.PI * cutoff); return 1 / (1 + tau / dt); }
  // Anchors follow the raw landmarks with no filter, and One Euro smooths only each point's offset from
  // its anchor: a head shake or turn moves the makeup in the same frame (device 10-25: it trailed
  // behind), while a still face keeps its steadiness. The anchor is the mouth centre near the mouth
  // and the face centre elsewhere, blended by canonical distance (no seam). Simulated at 30 fps, ±60 px:
  // 2 Hz shake max error 20.8 → 2.2 px, turn (mouth moving more than the face) 27.3 → 2.2 px.
  const ox = new Float32Array(N_LANDMARKS);
  const oy = new Float32Array(N_LANDMARKS);
  let mouthW = null;
  let eyePt = null;
  function eyePoints() {
    const m = new Uint8Array(N_LANDMARKS);
    for (const e of EYES) for (const i of e.contour) m[i] = 1;
    for (const e of EYE_LINES) for (const i of e.upper.concat(e.lower)) m[i] = 1;
    for (let i = N_MESH; i < N_LANDMARKS; i++) m[i] = 1;
    return m;
  }
  function mouthWeights() {
    const w = new Float32Array(N_LANDMARKS);
    let mx = 0, my = 0;
    for (const i of LIPS_OUTER) { mx += FACE_UV[2 * i]; my += FACE_UV[2 * i + 1]; }
    mx /= LIPS_OUTER.length; my /= LIPS_OUTER.length;
    const mw = Math.hypot(FACE_UV[2 * 61] - FACE_UV[2 * 291], FACE_UV[2 * 61 + 1] - FACE_UV[2 * 291 + 1]);
    for (let i = 0; i < N_MESH; i++) {
      const d = Math.hypot(FACE_UV[2 * i] - mx, FACE_UV[2 * i + 1] - my) / mw;
      const s = clamp((d - 0.6) / 0.9, 0, 1);
      w[i] = 1 - s * s * (3 - 2 * s);
    }
    return w;
  }
  // Head pose for smoothPose: similarity transform (Horn quaternion fit) from the filtered head-space shape to this frame's raw
  // landmarks, on points that move with the skull (forehead, nose bridge, temples, cheekbones, eye corners; no lips, no jaw).
  // Units: x and y·H/W (both in frame widths) and z (MediaPipe z is in frame widths too), so the fit is not squashed.
  const POSE_PTS = [10, 151, 9, 8, 168, 6, 197, 195, 5, 4, 234, 454, 93, 323, 127, 356, 21, 251, 54, 284, 103, 332, 33, 263, 133, 362, 116, 345];
  const hx = new Float32Array(N_LANDMARKS), hy = new Float32Array(N_LANDMARKS), hz = new Float32Array(N_LANDMARKS);
  const oz = new Float32Array(N_LANDMARKS);
  const prx = new Float32Array(N_LANDMARKS), pry = new Float32Array(N_LANDMARKS), prz = new Float32Array(N_LANDMARKS);
  const pose = { q: [1, 0, 0, 0], R: [1, 0, 0, 0, 1, 0, 0, 0, 1], s: 1, t: [0, 0, 0], ok: false };
  function fitPose(face, asp) {
    let cx = 0, cy = 0, cz = 0, px = 0, py = 0, pz = 0;
    const m = POSE_PTS.length;
    for (const i of POSE_PTS) { cx += hx[i]; cy += hy[i]; cz += hz[i]; px += face[i].x; py += face[i].y * asp; pz += face[i].z || 0; }
    cx /= m; cy /= m; cz /= m; px /= m; py /= m; pz /= m;
    let Sxx = 0, Sxy = 0, Sxz = 0, Syx = 0, Syy = 0, Syz = 0, Szx = 0, Szy = 0, Szz = 0, cc = 0;
    for (const i of POSE_PTS) {
      const ax = hx[i] - cx, ay = hy[i] - cy, az = hz[i] - cz;
      const bx = face[i].x - px, by = face[i].y * asp - py, bz = (face[i].z || 0) - pz;
      Sxx += ax * bx; Sxy += ax * by; Sxz += ax * bz; Syx += ay * bx; Syy += ay * by; Syz += ay * bz; Szx += az * bx; Szy += az * by; Szz += az * bz;
      cc += ax * ax + ay * ay + az * az;
    }
    if (cc < 1e-10) return false;
    const N = [
      Sxx + Syy + Szz, Syz - Szy, Szx - Sxz, Sxy - Syx,
      Syz - Szy, Sxx - Syy - Szz, Sxy + Syx, Szx + Sxz,
      Szx - Sxz, Sxy + Syx, -Sxx + Syy - Szz, Syz + Szy,
      Sxy - Syx, Szx + Sxz, Syz + Szy, -Sxx - Syy + Szz,
    ];
    // Largest eigenvector by power iteration on N + shift·I, warm-started from the last pose (it moves little between frames).
    let shift = 0;
    for (let k = 0; k < 16; k++) shift += Math.abs(N[k]);
    let q = pose.q.slice();
    for (let it = 0; it < 24; it++) {
      const r = [0, 0, 0, 0];
      for (let a = 0; a < 4; a++) { r[a] = shift * q[a]; for (let b = 0; b < 4; b++) r[a] += N[a * 4 + b] * q[b]; }
      const l = Math.hypot(r[0], r[1], r[2], r[3]) || 1;
      q = [r[0] / l, r[1] / l, r[2] / l, r[3] / l];
    }
    const w = q[0], x = q[1], y = q[2], z = q[3];
    const R = [
      w * w + x * x - y * y - z * z, 2 * (x * y - w * z), 2 * (x * z + w * y),
      2 * (x * y + w * z), w * w - x * x + y * y - z * z, 2 * (y * z - w * x),
      2 * (x * z - w * y), 2 * (y * z + w * x), w * w - x * x - y * y + z * z,
    ];
    // Scale: projection of the target on the rotated source.
    let num = 0;
    for (const i of POSE_PTS) {
      const ax = hx[i] - cx, ay = hy[i] - cy, az = hz[i] - cz;
      const bx = face[i].x - px, by = face[i].y * asp - py, bz = (face[i].z || 0) - pz;
      num += bx * (R[0] * ax + R[1] * ay + R[2] * az) + by * (R[3] * ax + R[4] * ay + R[5] * az) + bz * (R[6] * ax + R[7] * ay + R[8] * az);
    }
    const sc = num / cc;
    if (!(sc > 0.2 && sc < 5)) return false;
    pose.q = q; pose.R = R; pose.s = sc;
    pose.t = [px - sc * (R[0] * cx + R[1] * cy + R[2] * cz), py - sc * (R[3] * cx + R[4] * cy + R[5] * cz), pz - sc * (R[6] * cx + R[7] * cy + R[8] * cz)];
    return true;
  }
  function filterLandmarksPose(face, t, asp, n) {
    const reset = !filterReady || !pose.ok || t - filterT > 0.5;
    let cx = 0, cy = 0;
    for (let i = 0; i < n; i++) { cx += face[i].x; cy += face[i].y; }
    cx /= n; cy /= n;
    if (filterReady && t > filterT) faceSpeed += 0.3 * (Math.hypot(cx - lastCx, cy - lastCy) / (t - filterT) - faceSpeed);
    lastCx = cx; lastCy = cy;
    if (reset) {
      // Head space = this frame's camera space (identity pose).
      for (let i = 0; i < n; i++) { hx[i] = face[i].x; hy[i] = face[i].y * asp; hz[i] = face[i].z || 0; }
      pose.q = [1, 0, 0, 0]; pose.R = [1, 0, 0, 0, 1, 0, 0, 0, 1]; pose.s = 1; pose.t = [0, 0, 0];
    } else if (!fitPose(face, asp)) {
      return false;
    }
    // Raw landmarks in head space: R^T (p - t) / s.
    const R = pose.R, s = pose.s, T = pose.t;
    let hcx = 0, hcy = 0, hcz = 0, hmx = 0, hmy = 0, hmz = 0;
    for (let i = 0; i < n; i++) {
      const dx = face[i].x - T[0], dy = face[i].y * asp - T[1], dz = (face[i].z || 0) - T[2];
      prx[i] = (R[0] * dx + R[3] * dy + R[6] * dz) / s;
      pry[i] = (R[1] * dx + R[4] * dy + R[7] * dz) / s;
      prz[i] = (R[2] * dx + R[5] * dy + R[8] * dz) / s;
      hcx += prx[i]; hcy += pry[i]; hcz += prz[i];
    }
    hcx /= n; hcy /= n; hcz /= n;
    for (const i of LIPS_OUTER.concat(LIPS_INNER)) { hmx += prx[i]; hmy += pry[i]; hmz += prz[i]; }
    const nm = LIPS_OUTER.length + LIPS_INNER.length;
    hmx /= nm; hmy /= nm; hmz /= nm;
    // Same anchors as the translation-only filter, now in head space: the mouth centre near the mouth (jaw opening is not
    // filtered), the face centre elsewhere.
    const ax = (i) => hcx + mouthW[i] * (hmx - hcx), ay = (i) => hcy + mouthW[i] * (hmy - hcy), az = (i) => hcz + mouthW[i] * (hmz - hcz);
    if (reset) {
      for (let i = 0; i < n; i++) { ox[i] = prx[i] - ax(i); oy[i] = pry[i] - ay(i); oz[i] = prz[i] - az(i); dvx[i] = 0; dvy[i] = 0; }
      filterReady = true; filterT = t;
    } else {
      const dt = Math.max(0.001, t - filterT);
      filterT = t;
      const ad = euroAlpha(TUNING.smoothDCutoff, dt);
      const ES = TUNING.eyeSmooth;
      const adEye = euroAlpha(ES.dCutoff, dt);
      for (let i = 0; i < n; i++) {
        const x = prx[i] - ax(i), y = pry[i] - ay(i), z = prz[i] - az(i);
        const eyeI = eyePt[i] === 1;
        const adI = eyeI ? adEye : ad;
        dvx[i] += adI * ((x - ox[i]) / dt - dvx[i]);
        dvy[i] += adI * ((y - oy[i]) / dt - dvy[i]);
        const speed = Math.sqrt(dvx[i] * dvx[i] + dvy[i] * dvy[i]);
        const a = eyeI ? euroAlpha(ES.minCutoff + ES.beta * speed, dt) : euroAlpha(TUNING.smoothMinCutoff + TUNING.smoothBeta * speed, dt);
        ox[i] += a * (x - ox[i]);
        oy[i] += a * (y - oy[i]);
        oz[i] += a * (z - oz[i]);
      }
    }
    // Filtered head-space shape (the next fit's source), then back to the screen with this frame's unfiltered pose.
    for (let i = 0; i < n; i++) {
      hx[i] = ax(i) + ox[i]; hy[i] = ay(i) + oy[i]; hz[i] = az(i) + oz[i];
      sx[i] = s * (R[0] * hx[i] + R[1] * hy[i] + R[2] * hz[i]) + T[0];
      sy[i] = (s * (R[3] * hx[i] + R[4] * hy[i] + R[5] * hz[i]) + T[1]) / asp;
      sz[i] = s * (R[6] * hx[i] + R[7] * hy[i] + R[8] * hz[i]) + T[2];
    }
    pose.ok = true;
    return true;
  }
  function filterLandmarks(face, t, W, H) {
    const n = Math.min(N_LANDMARKS, face.length);
    if (!mouthW) mouthW = mouthWeights();
    if (!eyePt) eyePt = eyePoints();
    if (TUNING.smoothPose && W > 0 && H > 0 && n >= N_MESH && filterLandmarksPose(face, t, H / W, n)) return;
    // Off, or a failed fit: the translation-only filter below, restarted so the two paths never share state.
    if (pose.ok) { pose.ok = false; filterReady = false; }
    let cx = 0, cy = 0, mx = 0, my = 0;
    for (let i = 0; i < n; i++) { cx += face[i].x; cy += face[i].y; }
    cx /= n; cy /= n;
    if (filterReady && t > filterT) faceSpeed += 0.3 * (Math.hypot(cx - lastCx, cy - lastCy) / (t - filterT) - faceSpeed);
    lastCx = cx; lastCy = cy;
    for (const i of LIPS_OUTER.concat(LIPS_INNER)) { mx += face[i].x; my += face[i].y; }
    mx /= LIPS_OUTER.length + LIPS_INNER.length; my /= LIPS_OUTER.length + LIPS_INNER.length;
    const ax = (i) => cx + mouthW[i] * (mx - cx), ay = (i) => cy + mouthW[i] * (my - cy);
    if (!filterReady || t - filterT > 0.5) {
      for (let i = 0; i < n; i++) { ox[i] = face[i].x - ax(i); oy[i] = face[i].y - ay(i); sz[i] = face[i].z || 0; dvx[i] = 0; dvy[i] = 0; }
      filterReady = true; filterT = t;
    } else {
      const dt = Math.max(0.001, t - filterT);
      filterT = t;
      const ad = euroAlpha(TUNING.smoothDCutoff, dt);
      const ES = TUNING.eyeSmooth;
      const adEye = euroAlpha(ES.dCutoff, dt);
      for (let i = 0; i < n; i++) {
        const x = face[i].x - ax(i), y = face[i].y - ay(i);
        const eyeI = eyePt[i] === 1;
        const adI = eyeI ? adEye : ad;
        dvx[i] += adI * ((x - ox[i]) / dt - dvx[i]);
        dvy[i] += adI * ((y - oy[i]) / dt - dvy[i]);
        const speed = Math.sqrt(dvx[i] * dvx[i] + dvy[i] * dvy[i]);
        const a = eyeI ? euroAlpha(ES.minCutoff + ES.beta * speed, dt) : euroAlpha(TUNING.smoothMinCutoff + TUNING.smoothBeta * speed, dt);
        ox[i] += a * (x - ox[i]);
        oy[i] += a * (y - oy[i]);
        sz[i] += a * ((face[i].z || 0) - sz[i]);
      }
    }
    for (let i = 0; i < n; i++) { sx[i] = ax(i) + ox[i]; sy[i] = ay(i) + oy[i]; }
  }

  // ── UV masks: painted once (R = lips, G = blush, B = eyeshadow) ──────
  function lerp(a, b, t) { return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]; }
  function dist(a, b) { return Math.hypot(b[0] - a[0], b[1] - a[1]); }
  function centroid(list) {
    let x = 0, y = 0;
    for (const p of list) { x += p[0]; y += p[1]; }
    return [x / list.length, y / list.length];
  }
  function splinePath(c, p) {
    const n = p.length;
    c.moveTo(p[0][0], p[0][1]);
    for (let i = 0; i < n; i++) {
      const p0 = p[(i - 1 + n) % n], p1 = p[i], p2 = p[(i + 1) % n], p3 = p[(i + 2) % n];
      c.bezierCurveTo(
        p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6,
        p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6,
        p2[0], p2[1]
      );
    }
    c.closePath();
  }
  // Open Catmull–Rom: lid corners stay put; the stroke does not close into a ring.
  function openSpline(p, samples) {
    const n = p.length;
    if (n < 2) return p.slice();
    const s = samples || 6;
    const out = [];
    for (let i = 0; i < n - 1; i++) {
      const p0 = p[Math.max(0, i - 1)], p1 = p[i], p2 = p[i + 1], p3 = p[Math.min(n - 1, i + 2)];
      for (let h = 0; h < s; h++) {
        const t = h / s, t2 = t * t, t3 = t2 * t;
        out.push([
          0.5 * (2 * p1[0] + (-p0[0] + p2[0]) * t + (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2 + (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3),
          0.5 * (2 * p1[1] + (-p0[1] + p2[1]) * t + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2 + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3),
        ]);
      }
    }
    out.push(p[n - 1]);
    return out;
  }
  function boxBlur(src, S, r) { return boxBlurRect(src, S, S, r); }
  // Two box passes (≈ a smooth bell) over a W × H field.
  function* boxBlurGen(src, W, H, r) {
    if (r < 1) return src;
    let a = src;
    const b = new Float32Array(W * H);
    const w = 2 * r + 1;
    for (let pass = 0; pass < 2; pass++) {
      for (let y = 0; y < H; y++) {
        const row = y * W;
        let acc = 0;
        for (let x = -r; x <= r; x++) acc += a[row + clamp(x, 0, W - 1)];
        for (let x = 0; x < W; x++) {
          b[row + x] = acc / w;
          acc += a[row + Math.min(W - 1, x + r + 1)] - a[row + Math.max(0, x - r)];
        }
        if ((y & 31) === 31) yield;
      }
      const c = pass === 0 ? new Float32Array(W * H) : a;
      for (let x = 0; x < W; x++) {
        let acc = 0;
        for (let y = -r; y <= r; y++) acc += b[clamp(y, 0, H - 1) * W + x];
        for (let y = 0; y < H; y++) {
          c[y * W + x] = acc / w;
          acc += b[Math.min(H - 1, y + r + 1) * W + x] - b[Math.max(0, y - r) * W + x];
        }
        if ((x & 31) === 31) yield;
      }
      a = c;
    }
    return a;
  }
  function boxBlurRect(src, W, H, r) {
    if (r < 1) return src;
    let a = src;
    const b = new Float32Array(W * H);
    const w = 2 * r + 1;
    for (let pass = 0; pass < 2; pass++) {
      for (let y = 0; y < H; y++) {
        const row = y * W;
        let acc = 0;
        for (let x = -r; x <= r; x++) acc += a[row + clamp(x, 0, W - 1)];
        for (let x = 0; x < W; x++) {
          b[row + x] = acc / w;
          acc += a[row + Math.min(W - 1, x + r + 1)] - a[row + Math.max(0, x - r)];
        }
      }
      const c = pass === 0 ? new Float32Array(W * H) : a;
      for (let x = 0; x < W; x++) {
        let acc = 0;
        for (let y = -r; y <= r; y++) acc += b[clamp(y, 0, H - 1) * W + x];
        for (let y = 0; y < H; y++) {
          c[y * W + x] = acc / w;
          acc += b[Math.min(H - 1, y + r + 1) * W + x] - b[Math.max(0, y - r) * W + x];
        }
      }
      a = c;
    }
    return a;
  }
  // ── Face-fit style templates (data, like LINER_LOOKS). Right side in UV; side:true mirrors it. ──
  // ell: center = lerp of two landmarks (c: [a, b, mix]), toward = landmark, a / b = radii, in units of a reference length.
  // stroke: landmark chain, w = width. fit names a measured multiplier. ref: cheek | eye | nose | mouth | jaw.
  // Highlighter regions each face type turns on (11-11 user chart). Same table as lib/arFacePalette.ts (a test compares them).
  const HL_FACE_AREAS = {
    round: ['forehead', 'nose_bridge', 'chin'],
    square: ['forehead', 'under_eye', 'nose_bridge', 'chin'],
    oblong: ['forehead', 'under_eye', 'philtrum', 'chin', 'cheekbone'],
    oval: ['forehead', 'under_eye', 'nose_bridge', 'philtrum', 'chin'],
    heart: ['forehead', 'under_eye', 'nose_bridge', 'chin'],
    gaunt: ['forehead', 'under_eye', 'nose_bridge', 'chin', 'cheekbone'],
  };
  const HL_AREA_IDS = ['forehead', 'under_eye', 'nose_bridge', 'philtrum', 'chin', 'cheekbone'];
  // Face type: the user's pick, else the measured shape, else oval (the base positions every face shares). Areas: the user's
  // own set, else the face type's. The app computes the same (lib/arFacePalette.ts), so its chips show what is painted.
  function hlLayout(g, fitState) {
    const pick = g && HL_FACE_AREAS[g.hlFace] ? g.hlFace : null;
    const shape = pick || (fitState && HL_FACE_AREAS[fitState.shape] ? fitState.shape : 'oval');
    const own = g && Array.isArray(g.areas) ? g.areas.filter((a) => HL_AREA_IDS.indexOf(a) >= 0) : [];
    return { shape, areas: own.length ? own : HL_FACE_AREAS[shape] };
  }
  const HL_TEMPLATES = {
    natural_cheek: [{ t: 'ell', side: true, c: [111, 143, 0.3], to: 34, a: 0.45, b: 0.14, ref: 'cheek', alpha: 0.85, fit: 'cheekLen' }],
    glass_c_zone: [{ t: 'stroke', side: true, ids: [34, 143, 111, 117], w: 0.2, ref: 'cheek', alpha: 0.7, fit: 'cheekLen' }],
    nose_tip: [
      { t: 'stroke', ids: [168, 6, 197, 195, 5], w: 0.9, ref: 'nose', alpha: 1 },
      { t: 'ell', c: [4, 4, 0], to: 5, a: 0.6, b: 0.5, ref: 'nose', alpha: 1 },
    ],
    under_eye_smile: [{ t: 'ell', side: true, c: [145, 205, 0.35], to: 33, a: 0.5, b: 0.22, ref: 'eye', alpha: 0.65 }],
    cupid_bow: [{ t: 'ell', c: [0, 164, 0.55], to: 0, a: 0.45, b: 0.18, ref: 'eye', alpha: 1 }],
    forehead_center: [{ t: 'ell', c: [151, 9, 0.3], to: 8, a: 0.9, b: 0.5, ref: 'eye', alpha: 0.6 }],
  };
  // Shading styles (11-04, user list): where the product goes only. The face itself is never reshaped (AR_SPEC 1-3).
  const CONTOUR_TEMPLATES = {
    // Filled band from the jaw outline inward on the skin (not a single stroke). Extra chin / angle / side
    // patches follow measured ratios only.
    // Jawline: one continuous ribbon (JAW_RIBBON), not drawTemplate band (11-05 ribbon rewrite).
    jawline: [{ t: 'ribbon' }],
    // From the triangle under the brow head down both sides of the bridge, with a light touch around the tip.
    // Nose: not drawn by drawTemplate. Bridge sidewall + alar groove ribbon (NOSE_SHADE, noseShade in paintMasks).
    nose: [{ t: 'noseShade' }],
  };
  // Jawline shading (11-05 /ar-debug). Before: a straight-edged UV band from 132, two ellipses (jaw angle toward 132, chin
  // centre) and a screen-space quad from 132 toward the ear and 42% in toward the cheek (50 / 280). They met at 132 with
  // different profiles, the quad doubled the paint inside the mesh with hard edges (the angular patch on the cheek), and the
  // band's inner edge kinked at every landmark. Now: the jaw outline (one side, mirrored) is smoothed, and each atlas pixel
  // gets weight(t) × fade(distance / reach(t)): full on the outline, fading inward, from 0 under the ear to the chin.
  const JAW_RIBBON = {
    ids: [93, 132, 58, 172, 136, 150, 149, 176, 148, 152],
    weight: [0, 0.75, 1, 1, 1, 0.95, 0.9, 0.8, 0.72, 0.68],     // strength along the jaw: fades in under the ear
    reach: [1.0, 1.6, 1.8, 1.8, 1.6, 1.4, 1.2, 1.05, 0.95, 0.9], // inward reach × jaw reference length (123–147)
    core: 0.22,                                                  // share of the reach kept at full strength
  };
  // Runs a generator to the end (the sliced jobs step the same generators a few ms per frame).
  function drive(g) { let r = g.next(); while (!r.done) r = g.next(); return r.value; }
  // Soft ribbon along a landmark chain, max-combined into out (S × S). Self-contained (tests run it on the real atlas).
  function* ribbonFieldGen(P, weight, reach, core, S, out) {
    const ss = (a, b, x) => { const r = Math.min(1, Math.max(0, (x - a) / (b - a))); return r * r * (3 - 2 * r); };
    // Catmull-Rom through the chain: no corner at any landmark, so the inner edge has no kinks.
    const Q = [], Wt = [], Rc = [];
    const n = P.length, SUB = 8;
    for (let i = 0; i < n - 1; i++) {
      const p0 = P[Math.max(0, i - 1)], p1 = P[i], p2 = P[i + 1], p3 = P[Math.min(n - 1, i + 2)];
      for (let s = 0; s < SUB; s++) {
        const t = s / SUB, t2 = t * t, t3 = t2 * t;
        const f = (a, b, c, d) => 0.5 * (2 * b + (c - a) * t + (2 * a - 5 * b + 4 * c - d) * t2 + (3 * b - a - 3 * c + d) * t3);
        Q.push([f(p0[0], p1[0], p2[0], p3[0]), f(p0[1], p1[1], p2[1], p3[1])]);
        const e = t * t * (3 - 2 * t);
        Wt.push(weight[i] + (weight[i + 1] - weight[i]) * e);
        Rc.push(reach[i] + (reach[i + 1] - reach[i]) * e);
      }
    }
    Q.push(P[n - 1]); Wt.push(weight[n - 1]); Rc.push(reach[n - 1]);
    // Distance on a coarse node grid (every STEP px), each segment visiting only the nodes within its own reach, then
    // bilinear up to S: the field is smooth, and a per-pixel search over every segment took > 1 s.
    const STEP = 4, G = Math.ceil(S / STEP) + 1, m = Q.length - 1;
    const bestD = new Float32Array(G * G).fill(1e18), bestW = new Float32Array(G * G), bestR = new Float32Array(G * G);
    let gx0 = G, gy0 = G, gx1 = -1, gy1 = -1;
    for (let j = 0; j < m; j++) {
      const ax = Q[j][0], ay = Q[j][1], dx = Q[j + 1][0] - ax, dy = Q[j + 1][1] - ay;
      const ll = dx * dx + dy * dy, rr = Math.max(Rc[j], Rc[j + 1]);
      const sx0 = Math.max(0, Math.floor((Math.min(ax, ax + dx) - rr) / STEP)), sx1 = Math.min(G - 1, Math.ceil((Math.max(ax, ax + dx) + rr) / STEP));
      const sy0 = Math.max(0, Math.floor((Math.min(ay, ay + dy) - rr) / STEP)), sy1 = Math.min(G - 1, Math.ceil((Math.max(ay, ay + dy) + rr) / STEP));
      if (sx0 < gx0) gx0 = sx0; if (sy0 < gy0) gy0 = sy0; if (sx1 > gx1) gx1 = sx1; if (sy1 > gy1) gy1 = sy1;
      for (let gy = sy0; gy <= sy1; gy++) {
        for (let gx = sx0; gx <= sx1; gx++) {
          const px = gx * STEP, py = gy * STEP;
          let u = ll > 0 ? ((px - ax) * dx + (py - ay) * dy) / ll : 0;
          u = u < 0 ? 0 : u > 1 ? 1 : u;
          const ex = ax + dx * u - px, ey = ay + dy * u - py, d2 = ex * ex + ey * ey, g = gy * G + gx;
          if (d2 < bestD[g]) { bestD[g] = d2; bestW[g] = Wt[j] + (Wt[j + 1] - Wt[j]) * u; bestR[g] = Rc[j] + (Rc[j + 1] - Rc[j]) * u; }
        }
      }
      yield;
    }
    if (gx1 < 0) return out;
    const A = new Float32Array(G * G);
    for (let gy = gy0; gy <= gy1; gy++) {
      for (let gx = gx0; gx <= gx1; gx++) {
        const g = gy * G + gx;
        if (bestD[g] > 1e17) continue;
        const r = Math.sqrt(bestD[g]) / Math.max(bestR[g], 1e-3);
        A[g] = r >= 1 ? 0 : bestW[g] * (1 - ss(core, 1, r));
      }
    }
    for (let y = gy0 * STEP; y <= Math.min(S - 1, gy1 * STEP); y++) {
      const fy = y / STEP, iy = Math.min(G - 2, Math.floor(fy)), ty = fy - iy;
      for (let x = gx0 * STEP; x <= Math.min(S - 1, gx1 * STEP); x++) {
        const fx = x / STEP, ix = Math.min(G - 2, Math.floor(fx)), tx = fx - ix, g = iy * G + ix;
        const a = (A[g] * (1 - tx) + A[g + 1] * tx) * (1 - ty) + (A[g + G] * (1 - tx) + A[g + G + 1] * tx) * ty;
        const k = y * S + x;
        if (a > out[k]) out[k] = a;
      }
      if ((y & 31) === 31) yield;
    }
    return out;
  }
  function ribbonField(P, weight, reach, core, S, out) { return drive(ribbonFieldGen(P, weight, reach, core, S, out)); }
  // end ribbonField
  let jawRibbonMs = 0;  // last jawline ribbon paint time (HUD); runs once per style / measurement change, not per frame
  // Nose shading (11-06, device capture: the old stroke 55-193-122-196-3-51-45 converged on the bridge and the tip, so it
  // read as a line on the bridge and never reached the groove beside the nostril wing). Now one soft ribbon that starts under
  // the brow head, runs down the side wall of the bridge (between the bridge edge 122/196/3/51 and the base of the side wall
  // 245/174/236/134), then wraps the outside of the nostril wing in the alar groove (131 -> 49 -> 102 -> 64 -> 98).
  // A cut keeps the bridge centre (the slim highlight line), the nostril wing, the nostrils and the philtrum clean.
  const NOSE_SHADE = {
    // [a, b, t] = lerp(landmark a, landmark b, t) in the atlas.
    // Groove points sit just outside the nostril wing (toward 129 / 203): on the wing outline itself the cut erased half of them.
    pts: [[193, 55, 0.4], [193, 245, 0.15], [122, 245, 0.35], [196, 174, 0.4], [3, 236, 0.45], [51, 134, 0.5],
      [131, 220, 0.2], [49, 129, 0.2], [102, 129, 0.25], [64, 203, 0.3], [98, 203, 0.28]],
    weight: [0, 0.5, 0.75, 0.82, 0.85, 0.85, 0.85, 0.9, 0.9, 0.7, 0],
    // × bridge width (6-122). Wide on the side wall (a soft area, not a line), narrower in the groove so it stays off the cheek.
    reach: [0.9, 1.1, 1.25, 1.25, 1.2, 1.1, 0.95, 0.8, 0.75, 0.7, 0.6],
    core: 0.12,
    cut: [45, 220, 115, 48, 64, 98, 97, 2, 1, 4],   // nostril wing + nostrils + columella + top of the philtrum (one side)
    mid: [168, 6, 197, 195, 5, 4],                   // bridge centre line, kept as the slim highlight
    midWidth: 0.6,                                   // × bridge width
    cutFeather: 0.6,                                 // × bridge width: the groove edge fades instead of cutting
  };
  // Cheek hollow (11-06): the soft hollow under the cheekbone, from in front of the ear toward the mouth corner and fading out well
  // before it (137 -> 147 -> 187 -> 207). The jaw ribbon is the band below, the blush / highlighter zone the one above.
  const CHEEK_SHADE = {
    pts: [[137, 227, 0.15], [147, 123, 0.1], [187, 147, 0.05], [207, 187, 0.05], [206, 207, 0.4]],
    weight: [0.25, 0.7, 0.75, 0.55, 0],
    reach: [0.7, 0.85, 0.85, 0.75, 0.6],   // x jaw reference length (123-147)
    core: 0.15,
  };
  // begin faceShape
  // Face shape from the landmarks (11-06): 8 scale-free features, same definition as research/face_shape/features.py.
  // Coordinates are pixels (x * W, y * H, z * W). Left chain = one jaw side, right chain = its mirror.
  const FS_LEFT = [132, 58, 172, 136, 150, 149, 176, 148, 152];
  const FS_RIGHT = [361, 288, 397, 365, 379, 378, 400, 377, 152];
  function faceShapeFeatures(sx, sy, sz, W, H) {
    const P = (i) => [sx[i] * W, sy[i] * H, sz[i] * W];
    const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
    const len = (v) => Math.hypot(v[0], v[1], v[2]);
    const d = (a, b) => len(sub(P(a), P(b)));
    const angle = (a, b, c) => {
      const u = sub(P(a), P(b)), v = sub(P(c), P(b));
      const cs = (u[0] * v[0] + u[1] * v[1] + u[2] * v[2]) / Math.max(1e-9, len(u) * len(v));
      return Math.acos(Math.max(-1, Math.min(1, cs))) * 180 / Math.PI;
    };
    const width = d(234, 454), jaw = d(172, 397);
    let angSum = 0, curveSum = 0;
    for (const chain of [FS_LEFT, FS_RIGHT]) {
      angSum += angle(chain[1], chain[2], chain[4]);
      let mx = 0, sum = 0;
      for (let k = 1; k < chain.length - 1; k++) {
        const t = 180 - angle(chain[k - 1], chain[k], chain[k + 1]);
        mx = Math.max(mx, t); sum += t;
      }
      curveSum += mx / Math.max(1e-6, sum);
    }
    return {
      faceLong: d(10, 152) / width, cheekWide: width / jaw, foreheadW: d(54, 284) / width, jawEarW: d(132, 361) / width,
      chinW: d(148, 377) / jaw, jawAngle: angSum / 2, jawCurve: curveSum / 2, chinAngle: angle(148, 152, 377),
    };
  }
  function shapeProbs(model, f) {
    const z = model.features.map((k, i) => (f[k] - model.mean[i]) / model.std[i]);
    const logit = model.W.map((row, c) => row.reduce((s, w, i) => s + w * z[i], model.b[c]));
    const m = Math.max.apply(null, logit);
    const e = logit.map((v) => Math.exp(v - m));
    const sum = e.reduce((a, b) => a + b, 0);
    return e.map((v) => v / sum);
  }
  // Shading by face shape, as multipliers on the base shape of each part (the user's table, first values: to be tuned on a device).
  // jaw: per jaw part [ear, angle, mid, chin]; nose / cheek: one weight and one reach. The rules are blended by the class
  // probabilities, so a doubtful reading moves the shading a little and never flips it.
  const JAW_SHAPE_GROUP = [0, 1, 1, 1, 2, 2, 3, 3, 3, 3];
  const SHAPE_RULES = {
    round: { jaw: { w: [1, 1, 1, 1], r: [1.5, 1.35, 1.2, 1], core: 0.6, start: 0.35 }, nose: { w: 1, r: 1.1 }, cheek: { w: 1, r: 1.2 } },
    square: { jaw: { w: [1, 0.8, 1, 1], r: [1.3, 1.5, 1.2, 1], core: 0.5, start: 0 }, nose: { w: 1, r: 1 }, cheek: { w: 0.85, r: 1.1 } },
    oblong: { jaw: { w: [1, 1, 0.9, 0.55], r: [1, 1, 0.9, 0.7], core: 1, start: 0 }, nose: { w: 0.9, r: 0.95 }, cheek: { w: 0.8, r: 0.9 } },
    heart: { jaw: { w: [0.9, 0.9, 0.8, 0.3], r: [1, 1.1, 0.9, 0.6], core: 1, start: 0 }, nose: { w: 1.05, r: 1 }, cheek: { w: 0.9, r: 0.95 } },
    oval: { jaw: { w: [0.75, 0.75, 0.75, 0.75], r: [1, 1, 1, 1], core: 1, start: 0 }, nose: { w: 0.85, r: 1 }, cheek: { w: 0.75, r: 1 } },
  };
  // part: 'jaw' | 'nose' | 'cheek'. t: 0 = the default shape, 1 = fully personalized (anything between is an exact mix).
  function shadeProfile(part, classes, probs, t) {
    if (t === undefined) t = 1;
    const base = part === 'jaw' ? JAW_RIBBON : part === 'nose' ? NOSE_SHADE : CHEEK_SHADE;
    const weight = base.weight.slice(), reach = base.reach.slice();
    let core = base.core;
    if (probs && t > 0) {
      if (part === 'jaw') {
        const mw = [0, 0, 0, 0], mr = [0, 0, 0, 0];
        let mc = 0, ms = 0;
        classes.forEach((c, k) => {
          const R = SHAPE_RULES[c].jaw;
          for (let g = 0; g < 4; g++) { mw[g] += probs[k] * R.w[g]; mr[g] += probs[k] * R.r[g]; }
          mc += probs[k] * R.core;
          ms += probs[k] * R.start;
        });
        for (let i = 0; i < weight.length; i++) {
          weight[i] *= 1 + t * (mw[JAW_SHAPE_GROUP[i]] - 1);
          reach[i] *= 1 + t * (mr[JAW_SHAPE_GROUP[i]] - 1);
        }
        weight[0] = t * ms;   // where the shading starts under the ear (round faces: higher up the side cheek)
        core *= 1 + t * (mc - 1);
      } else {
        let mw = 0, mr = 0;
        classes.forEach((c, k) => { const R = SHAPE_RULES[c][part]; mw += probs[k] * R.w; mr += probs[k] * R.r; });
        for (let i = 0; i < weight.length; i++) { weight[i] *= 1 + t * (mw - 1); reach[i] *= 1 + t * (mr - 1); }
      }
    }
    return { weight, reach, core };
  }
  // end faceShape
  // Measured ratios of this face -> multipliers for the templates, and placement-text keys.
  function faceFitFrom(r) {
    const R = TUNING.faceFitRefs;
    const wide = r.cheekWide - R.cheekWide, long = r.faceLong - R.faceLong;
    const rec = [];
    if (wide > 0.08) rec.push('cheek_wide'); else if (wide < -0.08) rec.push('cheek_narrow');
    if (long > 0.1) rec.push('face_long'); else if (long < -0.1) rec.push('face_short');
    if (!rec.length) rec.push('balanced');
    const fit = {
      cheekLen: clamp(1 - 0.8 * wide, 0.75, 1.2),
    };
    return { fit, rec };
  }
  function paintMasks() {
    const S = TUNING.maskSize;
    const canvas = document.createElement('canvas');
    canvas.width = S; canvas.height = S;
    const c = canvas.getContext('2d', { willReadFrequently: true });
    const U = (i) => [FACE_UV[2 * i] * S, FACE_UV[2 * i + 1] * S];
    const pts = (list) => list.map(U);
    function layer(draw, feather) {
      c.globalCompositeOperation = 'source-over';
      c.clearRect(0, 0, S, S);
      draw();
      const d = c.getImageData(0, 0, S, S).data;
      const out = new Float32Array(S * S);
      for (let i = 0; i < S * S; i++) out[i] = d[i * 4 + 3] / 255;
      return boxBlur(out, S, Math.round(feather / 2));
    }
    const lipShape = layer(() => {
      c.fillStyle = '#fff';
      c.beginPath();
      splinePath(c, pts(LIPS_OUTER));
      c.fill();
    }, TUNING.lipEdgePx);
    const cornerR = dist(U(61), U(291)) * TUNING.cornerFadeSize;
    const cornerGlow = layer(() => {
      for (const p of [U(61), U(291)]) {
        const g = c.createRadialGradient(p[0], p[1], 0, p[0], p[1], cornerR);
        g.addColorStop(0, 'rgba(255,255,255,1)');
        g.addColorStop(1, 'rgba(255,255,255,0)');
        c.fillStyle = g;
        c.beginPath(); c.arc(p[0], p[1], cornerR, 0, Math.PI * 2); c.fill();
      }
    }, 0);
    const lip = new Float32Array(S * S);
    const lipFade = new Float32Array(S * S);
    const corner = new Float32Array(S * S);
    for (let i = 0; i < S * S; i++) {
      corner[i] = 1 - TUNING.cornerFadeStrength * cornerGlow[i];
      lipFade[i] = corner[i];
      lip[i] = lipShape[i] * lipFade[i];
    }
    const band = layer(() => {
      c.fillStyle = '#fff';
      c.strokeStyle = '#fff';
      c.lineWidth = TUNING.lipBandPx * 2;
      c.lineJoin = 'round';
      c.beginPath();
      splinePath(c, pts(LIPS_OUTER));
      c.fill();
      c.stroke();
    }, TUNING.lipFeatherPx);
    const faceW = dist(U(FACE_EDGES[0]), U(FACE_EDGES[1]));
    const blush = layer(() => {
      for (const cheek of CHEEKS) {
        const inner = U(cheek.inner), outer = U(cheek.outer);
        const center = lerp(lerp(inner, outer, 0.4), U(cheek.low), 0.25);
        c.save();
        c.translate(center[0], center[1]);
        c.rotate(Math.atan2(outer[1] - inner[1], outer[0] - inner[0]));
        c.scale(faceW * TUNING.blushSize[0], faceW * TUNING.blushSize[1]);
        const g = c.createRadialGradient(0, 0, 0, 0, 0, 1);
        g.addColorStop(0, 'rgba(255,255,255,1)');
        g.addColorStop(0.4, 'rgba(255,255,255,0.75)');
        g.addColorStop(0.75, 'rgba(255,255,255,0.3)');
        g.addColorStop(1, 'rgba(255,255,255,0)');
        c.fillStyle = g;
        c.beginPath(); c.arc(0, 0, 1, 0, Math.PI * 2); c.fill();
        c.restore();
      }
    }, TUNING.blushFeatherPx);
    const shadow = layer(() => {
      for (const eye of EYES) {
        const lid = pts(eye.lid);
        const crease = eye.brow.map((bi, j) => {
          const li = Math.round((j * (lid.length - 1)) / (eye.brow.length - 1));
          return lerp(lid[li], U(bi), TUNING.shadowCrease);
        });
        const lidC = centroid(lid), creaseC = centroid(crease);
        const g = c.createLinearGradient(lidC[0], lidC[1], creaseC[0], creaseC[1]);
        g.addColorStop(0, 'rgba(255,255,255,1)');
        g.addColorStop(0.55, 'rgba(255,255,255,0.85)');
        g.addColorStop(1, 'rgba(255,255,255,0.45)');
        c.fillStyle = g;
        c.beginPath(); splinePath(c, lid.concat(crease.slice().reverse())); c.fill();
        // Same product color under the outer lower lash (not the inner corner).
        const low = pts(eye.contour.slice(0, 9));
        const tail = low.slice(0, 6);
        const t0 = tail[0], t1 = tail[tail.length - 1], eyeW = dist(lid[0], lid[lid.length - 1]);
        const lg = c.createLinearGradient(t0[0], t0[1], t1[0], t1[1]);
        lg.addColorStop(0, 'rgba(255,255,255,1)');
        lg.addColorStop(1, 'rgba(255,255,255,0)');
        c.strokeStyle = lg; c.lineWidth = 0.28 * eyeW; c.lineCap = 'round'; c.lineJoin = 'round';
        c.beginPath(); tail.forEach((q, i) => (i ? c.lineTo(q[0], q[1]) : c.moveTo(q[0], q[1]))); c.stroke();
      }
    }, TUNING.shadowFeatherPx);
    // Highlighter and contour, drawn on one side and mirrored about the face midline.
    const midU = [1, 4, 5, 6, 168, 152, 10, 0, 17].reduce((a, i) => a + U(i)[0], 0) / 9;
    function bothSides(drawSide) {
      drawSide();
      c.save(); c.translate(2 * midU, 0); c.scale(-1, 1); drawSide(); c.restore();
    }
    function polyStroke(ids, width, alpha) {
      c.globalAlpha = alpha; c.lineWidth = width; c.lineCap = 'round'; c.lineJoin = 'round';
      c.beginPath(); ids.map(U).forEach((q, i) => (i ? c.lineTo(q[0], q[1]) : c.moveTo(q[0], q[1]))); c.stroke();
    }
    function ellipse(center, toward, rMajor, rMinor, alpha) {
      c.save(); c.globalAlpha = alpha; c.translate(center[0], center[1]);
      c.rotate(Math.atan2(toward[1] - center[1], toward[0] - center[0]));
      c.beginPath(); c.ellipse(0, 0, rMajor, rMinor, 0, 0, Math.PI * 2); c.fill(); c.restore();
    }
    const noseW = dist(U(6), U(122));
    const refLen = { cheek: dist(U(117), U(34)), eye: dist(U(33), U(133)), nose: noseW, mouth: dist(U(0), U(164)), jaw: dist(U(123), U(147)) };
    function drawTemplate(list, fit) {
      c.fillStyle = '#fff'; c.strokeStyle = '#fff';
      for (const e of list) {
        const k = refLen[e.ref] * (e.fit && fit ? fit[e.fit] : 1);
        const once = () => {
          if (e.t === 'band' && e.ids) {
            const o = U(e.toward || 4);
            const outer = e.ids.map(U);
            const inner = e.ids.map((id, j) => {
              const base = e.insets ? e.insets[j] : e.inset;
              const fk = e.insetFit && e.insetFit[j];
              const w = fk && fit && fit[fk] != null ? fit[fk] : (e.fit && fit && fit[e.fit] ? fit[e.fit] : 1);
              return lerp(U(id), o, base * w);
            });
            c.globalAlpha = e.alpha;
            c.beginPath();
            outer.forEach((q, i) => (i ? c.lineTo(q[0], q[1]) : c.moveTo(q[0], q[1])));
            inner.slice().reverse().forEach((q) => c.lineTo(q[0], q[1]));
            c.closePath();
            c.fill();
          } else if (e.t === 'stroke' && e.inset) {
            // Points pulled toward a landmark inside the face: a stroke on the outline itself falls in the edge fade.
            const o = U(e.toward || 4);
            c.globalAlpha = e.alpha; c.lineWidth = e.w * k; c.lineCap = 'round'; c.lineJoin = 'round';
            c.beginPath(); e.ids.map((i) => lerp(U(i), o, e.inset)).forEach((q, i) => (i ? c.lineTo(q[0], q[1]) : c.moveTo(q[0], q[1]))); c.stroke();
          } else if (e.t === 'stroke') polyStroke(e.ids, e.w * k, e.alpha);
          else {
            const a = U(e.c[0]), b = U(e.c[1]), ctr = lerp(a, b, e.c[2]), to = U(e.to);
            ellipse(ctr, to, e.a * k, e.b * refLen[e.ref], e.alpha);
          }
        };
        if (e.side) bothSides(once); else once();
      }
      c.globalAlpha = 1;
    }
    const highlight = layer(() => {
      c.fillStyle = '#fff'; c.strokeStyle = '#fff';
      bothSides(() => {
        // Cheekbone apex, long toward the temple; inner eye corner.
        const apex = lerp(U(111), U(143), 0.3);
        ellipse(apex, U(34), 0.55 * dist(U(117), U(34)), 0.16 * dist(U(117), U(34)), 1);
        const eyeW = dist(U(33), U(133));
        c.globalAlpha = 0.5; c.beginPath(); const ic = lerp(U(133), U(168), 0.25); c.arc(ic[0], ic[1], 0.12 * eyeW, 0, Math.PI * 2); c.fill();
      });
      // Nose bridge and above the Cupid's bow (on the midline).
      polyStroke([168, 6, 197, 195, 5], 0.9 * noseW, 0.7);
      // Forehead centre, and under the eyes (soft ellipse below the lower lid, along the eye axis).
      const fc = lerp(U(151), U(9), 0.3), fw = dist(U(33), U(133));
      ellipse(fc, [fc[0] + 1, fc[1]], 0.9 * fw, 0.5 * fw, 0.55);
      bothSides(() => {
        const o = U(33), inn = U(133), c0 = lerp(U(145), U(205), 0.35);
        ellipse(c0, [c0[0] + (o[0] - inn[0]), c0[1] + (o[1] - inn[1])], 0.5 * fw, 0.22 * fw, 0.65);
      });
      c.globalAlpha = 0.6; c.beginPath(); const cb = lerp(U(0), U(164), 0.55); c.arc(cb[0], cb[1], 0.35 * dist(U(0), U(164)), 0, Math.PI * 2); c.fill();
      c.globalAlpha = 1;
    }, TUNING.hlFeatherPx);
    const contour = layer(() => {
      c.strokeStyle = '#fff';
      bothSides(() => {
        const base = dist(U(123), U(147));
        // Hollow under the cheekbone, ear → toward the mouth, thinning out.
        polyStroke([93, 177], 1.0 * base, 0.9); polyStroke([177, 147], 0.8 * base, 0.8); polyStroke([147, 187], 0.5 * base, 0.55);
        // Jawline and forehead / temple edge (half of each stroke falls off the face, leaving an inner band).
        polyStroke([132, 58, 172, 136, 150, 149, 176], 0.7 * base, 0.8);
        polyStroke([127, 162, 21, 54, 103, 67, 109], 0.8 * base, 0.6);
        // Sides of the nose.
        polyStroke([193, 122, 196, 3], 0.5 * noseW, 0.5);
      });
      c.globalAlpha = 1;
    }, TUNING.contourFeatherPx);
    // 0 at the face outline, 1 a little inside: the mesh edge often sits on background or hair, and a
    // contour band painted there drew a pale outline around the face (LaPa 10-25).
    const FACE_OVAL = [10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288, 397, 365, 379, 378, 400, 377, 152,
      148, 176, 149, 150, 136, 172, 58, 132, 93, 234, 127, 162, 21, 54, 103, 67, 109];
    const faceFill = layer(() => { c.fillStyle = '#fff'; c.beginPath(); pts(FACE_OVAL).forEach((q, i) => (i ? c.lineTo(q[0], q[1]) : c.moveTo(q[0], q[1]))); c.closePath(); c.fill(); }, TUNING.faceEdgeFadePx);
    // Foundation gets its own wider outline fade and an S-curve, so the product thins out instead of ending at a rim.
    // The top of the oval is not an edge for foundation: the forehead cap continues it, so those points are pushed up
    // (out of the atlas) and only the sides and jaw fade.
    const foundFill = layer(() => {
      c.fillStyle = '#fff'; c.beginPath();
      FACE_OVAL.forEach((idx, i) => {
        const q = U(idx), k = FOREHEAD_CAP.indexOf(idx), lift = k < 0 ? 0 : (CAP_W[k] > 0 ? 0.2 * S : 0);
        const y = q[1] + lift;
        i ? c.lineTo(q[0], y) : c.moveTo(q[0], y);
      });
      c.closePath(); c.fill();
    }, TUNING.foundEdgeFadePx);
    const eyesCut = layer(() => {
      c.fillStyle = '#fff';
      for (const eye of EYES) {
        c.beginPath();
        pts(eye.contour).forEach((q, i) => (i ? c.lineTo(q[0], q[1]) : c.moveTo(q[0], q[1])));
        c.closePath(); c.fill();
      }
    }, 8);
    const browCut = layer(() => {
      c.fillStyle = '#fff';
      for (const ids of [BROWS.slice(0, 10), BROWS.slice(10)]) {
        c.beginPath();
        ids.map(U).forEach((q, i) => (i ? c.lineTo(q[0], q[1]) : c.moveTo(q[0], q[1])));
        c.closePath(); c.fill();
      }
    }, 8);
    // Second shadow color: a wedge at each eye's outer corner and a stroke along the lower lash line
    // (outer → inner, fading), both anchored on the eye's own landmarks.
    const shadowDark = layer(() => {
      for (const e of EYE_LINES) {
        const up = e.upper.map(U), low = e.lower.map(U);
        const outer = up[0], inner = up[up.length - 1], eyeW = dist(outer, inner);
        const c0 = lerp(outer, centroid(e.brow.map(U)), 0.12);
        const g = c.createRadialGradient(c0[0], c0[1], 0, c0[0], c0[1], 0.55 * eyeW);
        g.addColorStop(0, 'rgba(255,255,255,1)');
        g.addColorStop(0.55, 'rgba(255,255,255,0.7)');
        g.addColorStop(1, 'rgba(255,255,255,0)');
        c.fillStyle = g;
        c.beginPath(); c.arc(c0[0], c0[1], 0.55 * eyeW, 0, Math.PI * 2); c.fill();
        const tail = low.slice(0, 6), t0 = tail[0], t1 = tail[tail.length - 1];
        const lg = c.createLinearGradient(t0[0], t0[1], t1[0], t1[1]);
        lg.addColorStop(0, 'rgba(255,255,255,1)');
        lg.addColorStop(1, 'rgba(255,255,255,0)');
        c.strokeStyle = lg; c.lineWidth = 0.34 * eyeW; c.lineCap = 'round'; c.lineJoin = 'round';
        c.beginPath(); tail.forEach((q, i) => (i ? c.lineTo(q[0], q[1]) : c.moveTo(q[0], q[1]))); c.stroke();
      }
    }, TUNING.shadow2Feather);
    // Selectable highlighter areas (a look names the ones it wants): R forehead, G nose bridge, B under
    // the eyes, A chin. Mask 2's R keeps the default set for products that name none.
    const eyeWuv = dist(U(33), U(133));
    const areaForehead = layer(() => {
      c.fillStyle = '#fff';
      const fc = lerp(U(151), U(9), 0.3);
      ellipse(fc, [fc[0] + 1, fc[1]], 0.9 * eyeWuv, 0.5 * eyeWuv, 0.7);
    }, TUNING.hlFeatherPx);
    const areaNose = layer(() => { c.strokeStyle = '#fff'; polyStroke([168, 6, 197, 195, 5], 0.9 * noseW, 0.8); c.globalAlpha = 1; }, TUNING.hlFeatherPx);
    const areaUnder = layer(() => {
      c.fillStyle = '#fff';
      bothSides(() => {
        const o = U(33), inn = U(133), c0 = lerp(U(145), U(205), 0.35);
        ellipse(c0, [c0[0] + (o[0] - inn[0]), c0[1] + (o[1] - inn[1])], 0.5 * eyeWuv, 0.22 * eyeWuv, 0.8);
      });
    }, TUNING.hlFeatherPx);
    const areaChin = layer(() => {
      c.fillStyle = '#fff';
      const cc = lerp(U(152), U(17), 0.35);
      ellipse(cc, [cc[0] + 1, cc[1]], 0.5 * eyeWuv, 0.25 * eyeWuv, 0.7);
    }, TUNING.hlFeatherPx);
    const rgba3 = new Uint8Array(S * S * 4);
    const rgba2 = new Uint8Array(S * S * 4);
    for (let i = 0; i < S * S; i++) {
      const inside = clamp01((faceFill[i] - 0.5) * 2);
      rgba3[i * 4] = Math.round(clamp01(areaForehead[i] * inside) * 255);
      rgba3[i * 4 + 1] = Math.round(clamp01(areaNose[i] * inside) * 255);
      rgba3[i * 4 + 2] = Math.round(clamp01(areaUnder[i] * inside) * 255);
      rgba3[i * 4 + 3] = Math.round(clamp01(areaChin[i] * inside) * 255);
      rgba2[i * 4] = Math.round(clamp01(highlight[i] * inside) * 255);
      rgba2[i * 4 + 1] = Math.round(clamp01(contour[i] * inside) * 255);
      rgba2[i * 4 + 2] = Math.round(clamp01(shadowDark[i] * inside) * 255);
      const fe = clamp01((foundFill[i] - TUNING.foundEdgeLo) / (TUNING.foundEdgeHi - TUNING.foundEdgeLo));
      const foundInside = fe * fe * (3 - 2 * fe);
      rgba2[i * 4 + 3] = Math.round(clamp01(foundInside * (1 - lipShape[i]) * (1 - eyesCut[i]) * (1 - browCut[i])) * 255);
    }
    const rgba = new Uint8Array(S * S * 4);
    for (let i = 0; i < S * S; i++) {
      // R: only the inner and corner fades (over the whole band); the screen-space outline cuts the
      // outer edge, so the UV spline's per-triangle warp never shows (10-25).
      rgba[i * 4] = Math.round(clamp01(band[i] > 0.01 ? lipFade[i] : 0) * 255);
      rgba[i * 4 + 1] = Math.round(clamp01(blush[i]) * 255);
      rgba[i * 4 + 2] = Math.round(clamp01(shadow[i]) * 255);
      rgba[i * 4 + 3] = Math.round(clamp01(band[i] * corner[i]) * 255);
    }
    const at = (arr, i) => arr[clamp(Math.round(FACE_UV[2 * i + 1] * S), 0, S - 1) * S + clamp(Math.round(FACE_UV[2 * i] * S), 0, S - 1)];
    const lipVerts = [], skinVerts = [];
    const excluded = new Set(BROWS.concat(EYES[0].contour, EYES[1].contour));
    for (let i = 0; i < N_MESH; i++) {
      if (at(lip, i) > 0.6) lipVerts.push(i);
      else if (at(lip, i) < 0.01 && at(shadow, i) < 0.01 && !excluded.has(i)) skinVerts.push(i);
    }
    // Jawline ribbon on both sides (the right one mirrored about the face midline, like bothSides). Its outer edge is the
    // mesh outline itself, so it is not multiplied by the outline fade (the darkest part sits on the jaw).
    // ── Shading zone masks (11-06). Every part is a generator that yields every ~1-3 ms of phone time: the personalized mask is
    // built a few ms per frame (stepJob) while the default shading keeps showing, and the sync wrappers (used by the other styles
    // and by the tests) drive the very same code to the end. ──
    function* layerGen(draw, feather) {
      c.globalCompositeOperation = 'source-over';
      c.clearRect(0, 0, S, S);
      draw();
      const d = c.getImageData(0, 0, S, S).data;
      const out = new Float32Array(S * S);
      for (let i = 0; i < S * S; i++) { out[i] = d[i * 4 + 3] / 255; if ((i & 0x7fff) === 0x7fff) yield; }
      return yield* boxBlurGen(out, S, S, Math.round(feather / 2));
    }
    // Same as layerGen for a shape that lives in one rectangle (x0, y0, w, h; padded by the caller to at least the blur radius):
    // only that part is read back and blurred, in short steps. Returns { x0, y0, w, h, data }.
    function* layerRectGen(draw, feather, x0, y0, w, h) {
      c.globalCompositeOperation = 'source-over';
      c.clearRect(0, 0, S, S);
      draw();
      const d = c.getImageData(x0, y0, w, h).data;
      yield;
      const out = new Float32Array(w * h);
      for (let i = 0; i < w * h; i++) { out[i] = d[i * 4 + 3] / 255; if ((i & 0x7fff) === 0x7fff) yield; }
      return { x0, y0, w, h, data: yield* boxBlurGen(out, w, h, Math.round(feather / 2)) };
    }
    // One part on both sides (the right side mirrored about the face midline, like bothSides), max-combined into out.
    function* ribbonPair(side, prof, unit, out) {
      const reach = prof.reach.map((v) => v * unit);
      yield* ribbonFieldGen(side, prof.weight, reach, prof.core, S, out);
      yield* ribbonFieldGen(side.map((q) => [2 * midU - q[0], q[1]]), prof.weight, reach, prof.core, S, out);
      return out;
    }
    function* noseShadeGen(prof) {
      const R = NOSE_SHADE, nw = refLen.nose, out = new Float32Array(S * S);
      yield* ribbonPair(R.pts.map((q) => lerp(U(q[0]), U(q[1]), q[2])), prof, nw, out);
      // The cut (nostril wing, nostrils, philtrum top, bridge centre line) lives in this rectangle: both sides + the line + the blur.
      const pad = Math.ceil(R.midWidth * nw + R.cutFeather * nw) + 8;
      let bx0 = S, by0 = S, bx1 = 0, by1 = 0;
      for (const id of R.cut.concat(R.mid)) {
        const q = U(id);
        for (const x of [q[0], 2 * midU - q[0]]) { bx0 = Math.min(bx0, x); bx1 = Math.max(bx1, x); }
        by0 = Math.min(by0, q[1]); by1 = Math.max(by1, q[1]);
      }
      const rx0 = Math.max(0, Math.floor(bx0 - pad)), ry0 = Math.max(0, Math.floor(by0 - pad));
      const rw = Math.min(S, Math.ceil(bx1 + pad)) - rx0, rh = Math.min(S, Math.ceil(by1 + pad)) - ry0;
      const cut = yield* layerRectGen(() => {
        c.fillStyle = '#fff'; c.strokeStyle = '#fff';
        bothSides(() => {
          c.beginPath(); R.cut.map(U).forEach((q, i) => (i ? c.lineTo(q[0], q[1]) : c.moveTo(q[0], q[1]))); c.closePath(); c.fill();
        });
        polyStroke(R.mid, R.midWidth * nw, 1);
        c.globalAlpha = 1;
      }, Math.round(R.cutFeather * nw), rx0, ry0, rw, rh);
      for (let y = 0; y < cut.h; y++) {
        const o = (cut.y0 + y) * S + cut.x0, r = y * cut.w;
        for (let x = 0; x < cut.w; x++) out[o + x] *= 1 - cut.data[r + x];
        if ((y & 15) === 15) yield;
      }
      return out;
    }
    // Its outer edge is the mesh outline itself, so it is not multiplied by the outline fade (the darkest part sits on the jaw).
    function* jawRibbonGen(prof) {
      return yield* ribbonPair(JAW_RIBBON.ids.map(U), prof, refLen.jaw, new Float32Array(S * S));
    }
    function* cheekShadeGen(prof) {
      return yield* ribbonPair(CHEEK_SHADE.pts.map((q) => lerp(U(q[0]), U(q[1]), q[2])), prof, refLen.jaw, new Float32Array(S * S));
    }
    const shapeClasses = () => TUNING.faceShapeModel.classes;
    const fitBlend = (fit) => (fit && fit.blend != null ? fit.blend : 1);
    function jawRibbon(fit) { return drive(jawRibbonGen(shadeProfile('jaw', shapeClasses(), fit && fit.shapeP, fitBlend(fit)))); }
    function noseShade(fit) { return drive(noseShadeGen(shadeProfile('nose', shapeClasses(), fit && fit.shapeP, fitBlend(fit)))); }
    function cheekShade(fit) { return drive(cheekShadeGen(shadeProfile('cheek', shapeClasses(), fit && fit.shapeP, fitBlend(fit)))); }
    // The whole shading channel (jaw ribbon + nose + cheek hollow) as G values 0-255. fit null = the default shape.
    function* autoGen(fit) {
      const cls = shapeClasses(), probs = fit && fit.shapeP;
      const jk = yield* jawRibbonGen(shadeProfile('jaw', cls, probs, 1));
      const nk = yield* noseShadeGen(shadeProfile('nose', cls, probs, 1));
      const ck = TUNING.cheekHollow ? yield* cheekShadeGen(shadeProfile('cheek', cls, probs, 1)) : null;
      const g = new Uint8Array(S * S);
      // One strength drives the whole channel (the jawline's 0.85 x intensity), so nose and cheek are scaled to contourCoverage.
      const scale = Math.min(1, TUNING.contourCoverage / 0.85);
      for (let i = 0; i < S * S; i++) {
        const inside = clamp01((faceFill[i] - 0.5) * 2);
        // The ribbon skips the outline fade; the nose bridge and the cheek hollow keep it.
        g[i] = Math.round(clamp01(Math.max(jk[i], (ck ? Math.max(nk[i], ck[i]) : nk[i]) * inside * scale)) * 255);
        if ((i & 0x7fff) === 0x7fff) yield;
      }
      return g;
    }
    // Default shading (no face measurement) and personalized shading (from the measured face shape); one background job at a time.
    let autoDefaultG = null, autoPersonalG = null, autoG = null, job = null, lastJob = null, rgba2Prev = null;
    function startJob(label, gen) { job = { label, gen, ms: 0, steps: 0, maxStep: 0 }; }
    function stepJob(budgetMs) {
      if (!job) return;
      const t0 = performance.now();
      let r = { done: false };
      try {
        do {
          const s0 = performance.now();
          r = job.gen.next();
          const d = performance.now() - s0;
          if (d > job.maxStep) job.maxStep = d;
          job.steps++;
        } while (!r.done && performance.now() - t0 < budgetMs);
      } catch (e) { job = null; lastJob = { label: 'error', ms: 0, steps: 0 }; return; }
      job.ms += performance.now() - t0;
      if (r.done) {
        if (job.label === 'default') autoDefaultG = r.value; else autoPersonalG = r.value;
        jawRibbonMs = job.ms;
        lastJob = { label: job.label, ms: job.ms, steps: job.steps, maxStep: job.maxStep };
        job = null;
      }
    }
    // The default shading is needed from the first tracked frame: if the idle job has not finished it is built now (never waits).
    function ensureDefault() {
      if (!autoDefaultG) {
        const t0 = performance.now();
        if (job && job.label === 'default') { const j = job; job = null; autoDefaultG = drive(j.gen); }   // finish the idle job
        else autoDefaultG = drive(autoGen(null));
        lastJob = { label: 'default (built on the spot)', ms: performance.now() - t0, steps: 0, maxStep: performance.now() - t0 };
        jawRibbonMs = lastJob.ms;
      }
      return autoDefaultG;
    }
    function currentAuto() { if (!autoG) autoG = ensureDefault(); return autoG; }
    function writeG(g) { for (let i = 0; i < S * S; i++) rgba2[i * 4 + 1] = g[i]; }
    function startPersonal(fit) { autoPersonalG = null; startJob('personal', autoGen(fit)); }
    function setAuto(kind) { autoG = kind === 'personal' && autoPersonalG ? autoPersonalG : ensureDefault(); writeG(autoG); }
    function blendAuto(t) {
      const a = ensureDefault(), b = autoPersonalG || a, g = new Uint8Array(S * S);
      for (let i = 0; i < S * S; i++) g[i] = Math.round(a[i] + (b[i] - a[i]) * t);
      autoG = g; writeG(g);
    }
    function snapshotPrev() { if (!rgba2Prev) rgba2Prev = new Uint8Array(rgba2.length); rgba2Prev.set(rgba2); return rgba2Prev; }
    // Highlighter by face type (11-11). UV units below are shares of the atlas (v points up: brow top 0.744, landmark 151 at
    // 0.809, mesh top 10 at 0.893). The forehead sits between 151 and 10, above the brows: the old mask centred it below 151
    // and its lower half reached the brows / glabella (user capture 11-11).
    function drawHlFace(shape, areas) {
      c.fillStyle = '#fff'; c.strokeStyle = '#fff';
      const on = (a) => areas.indexOf(a) >= 0;
      const u = (v) => v * S;
      const up = (q) => [q[0], q[1] + 1], side = (q) => [q[0] + 1, q[1]];
      // A soft blob: alpha falls off smoothly to 0 at the rim (radial gradient, ~Gaussian), so no ellipse edge is ever drawn.
      const soft = (ctr, toward, rx, ry, alpha) => {
        c.save(); c.translate(ctr[0], ctr[1]); c.rotate(Math.atan2(toward[1] - ctr[1], toward[0] - ctr[0])); c.scale(rx, ry);
        const g = c.createRadialGradient(0, 0, 0, 0, 0, 1);
        g.addColorStop(0, 'rgba(255,255,255,' + alpha + ')');
        g.addColorStop(0.25, 'rgba(255,255,255,' + alpha * 0.82 + ')');
        g.addColorStop(0.5, 'rgba(255,255,255,' + alpha * 0.45 + ')');
        g.addColorStop(0.75, 'rgba(255,255,255,' + alpha * 0.14 + ')');
        g.addColorStop(1, 'rgba(255,255,255,0)');
        c.fillStyle = g; c.beginPath(); c.arc(0, 0, 1, 0, Math.PI * 2); c.fill(); c.restore();
      };
      if (on('forehead')) {
        // Wide and low on the forehead (never a round spot), two overlapping soft blobs of different size and place so the
        // brightest part has no centre to read as a shape: a broad main one and a smaller one a little up and off to one side.
        // Round / oval: taller; oblong / gaunt: wider; square / heart: between. Strength is low: the shader adds only light.
        // The highlight only exists on the mesh, which ends at landmark 10 (v 0.893): the blobs fade to 0 before it (a blob running
        // past it was cut there, the steepest edge in the headless check), and well above the brows (v 0.744).
        const f = lerp(U(151), U(10), 0.15);
        const wide = shape === 'oblong' || shape === 'gaunt' ? 1.25 : shape === 'round' || shape === 'oval' ? 0.95 : 1.1;
        const tall = shape === 'round' || shape === 'oval' ? 1.15 : 0.9;
        const a = shape === 'heart' ? 0.5 : shape === 'gaunt' ? 0.6 : 0.7;
        soft(f, side(f), u(0.15) * wide, u(0.05) * tall, a);
        const f2 = [f[0] + u(0.026), f[1] - u(0.008)];
        soft(f2, side(f2), u(0.09) * wide, u(0.035) * tall, a * 0.7);
      }
      if (on('nose_bridge')) {
        // T-zone: the bridge and the tip.
        polyStroke([168, 6, 197, 195, 5], (shape === 'round' ? 0.75 : 0.9) * noseW, shape === 'gaunt' ? 0.6 : 0.75);
        const tip = U(4);
        ellipse(tip, up(tip), u(0.016), u(0.014), shape === 'gaunt' ? 0.55 : 0.7);
      }
      if (on('under_eye')) {
        // Triangle under the eye, point down toward the cheek; square / heart: larger, out toward the side of the cheek.
        const big = shape === 'square' || shape === 'heart';
        const k = big ? 1.2 : 1, a = shape === 'gaunt' ? 0.55 : 0.7;
        bothSides(() => {
          const t = [lerp(U(121), U(133), 0.2), lerp(U(117), U(111), 0.5), U(101)];
          const m = centroid(t), off = big ? [-0.012 * S, 0] : [0, 0];
          c.globalAlpha = a; c.beginPath();
          t.forEach((q, i) => { const x = m[0] + (q[0] - m[0]) * k + off[0], y = m[1] + (q[1] - m[1]) * k + off[1]; if (i) c.lineTo(x, y); else c.moveTo(x, y); });
          c.closePath(); c.fill(); c.globalAlpha = 1;
        });
      }
      if (on('cheekbone')) {
        // Wide across the cheekbone (oblong); rounder and softer for a gaunt cheek (volume).
        bothSides(() => {
          const q = lerp(U(117), U(123), 0.3);
          ellipse(q, side(q), u(0.07), u(shape === 'gaunt' ? 0.032 : 0.024), shape === 'gaunt' ? 0.6 : 0.7);
        });
      }
      if (on('philtrum')) {
        // Above the Cupid's bow, kept clear of the lip line (0 at v 0.347) even after the 18 px feather.
        const q = lerp(U(0), U(164), 0.65);
        ellipse(q, up(q), u(0.012), u(0.009), 0.6);
      }
      if (on('chin')) {
        const q = lerp(U(152), U(17), 0.35);
        if (shape === 'oblong') ellipse(q, side(q), u(0.045), u(0.02), 0.75);
        else if (shape === 'square') ellipse(q, side(q), u(0.028), u(0.028), 0.7);
        else ellipse(q, up(q), u(0.035), u(0.025), shape === 'gaunt' ? 0.55 : shape === 'heart' ? 0.8 : 0.7);
      }
      c.globalAlpha = 1;
    }
    // Face-fit: redraw only the highlighter (R) and shading (G) channels of mask 2 for a style and measured fit.
    // A style that is absent keeps the default layer; the caller re-uploads rgba2.
    function repaintHlContour(hlStyle, contourStyle, fit, layout) {
      const hlT = hlStyle && HL_TEMPLATES[hlStyle], coT = contourStyle && CONTOUR_TEMPLATES[contourStyle];
      const h = hlT ? layer(() => drawTemplate(hlT, fit), TUNING.hlFeatherPx) : layout ? layer(() => drawHlFace(layout.shape, layout.areas), TUNING.hlFeatherPx) : highlight;
      // 'auto' (the shading zone, 11-06): jawline ribbon + nose + cheek hollow together, whatever style a look or chat message named.
      // The mask is the cached one (default, or the personalized one once it is ready): a highlighter change never recomputes it.
      if (contourStyle === 'auto') {
        const g = currentAuto();
        for (let i = 0; i < S * S; i++) {
          const inside = clamp01((faceFill[i] - 0.5) * 2);
          rgba2[i * 4] = Math.round(clamp01(h[i] * inside) * 255);
          rgba2[i * 4 + 1] = g[i];
        }
        return;
      }
      const jawEdge = !!(coT && coT[0] && coT[0].t === 'ribbon');
      const k = jawEdge ? jawRibbon(fit) : contourStyle === 'nose' ? noseShade(fit) : coT ? layer(() => drawTemplate(coT, fit), TUNING.contourFeatherPx) : contour;
      for (let i = 0; i < S * S; i++) {
        const inside = clamp01((faceFill[i] - 0.5) * 2);
        rgba2[i * 4] = Math.round(clamp01(h[i] * inside) * 255);
        rgba2[i * 4 + 1] = Math.round(clamp01(k[i] * (jawEdge ? 1 : inside)) * 255);
      }
    }
    return {
      size: S, rgba, rgba2, rgba3, lipVerts, skinVerts, repaintHlContour,
      stepJob, startJob, startDefault: () => { if (!autoDefaultG && !job) startJob('default', autoGen(null)); }, startPersonal,
      personalReady: () => !!autoPersonalG, setAuto, blendAuto, snapshotPrev,
      jobInfo: () => ({ running: job ? job.label : '', last: lastJob, defaultReady: !!autoDefaultG }),
    };
  }

  // ── Mesh (positions, normals) ────────────────────────────────────────
  // Forehead cap: the face mesh ends at landmark 10, well below the hairline. A strip above the upper oval carries
  // foundation only (aUv = (t: 0 at the oval, 1 at the top; w: weight along the chain)); the skin mask stops it at the hair.
  const FOREHEAD_CAP = [127, 162, 21, 54, 103, 67, 109, 10, 338, 297, 332, 284, 251, 389, 356];
  const CAP_W = FOREHEAD_CAP.map((_, i, a) => (i === 0 || i === a.length - 1 ? 0 : i === 1 || i === a.length - 2 ? 0.6 : 1));
  const NC = FOREHEAD_CAP.length;
  const capPos = new Float32Array(NC * 2 * 3);
  const capNrm = new Float32Array(NC * 2 * 3);
  const capUv = new Float32Array(NC * 2 * 2);
  const capIdx = [];
  for (let i = 0; i < NC; i++) {
    capUv[i * 4] = 0; capUv[i * 4 + 1] = Math.min(1, CAP_W[i] / 0.5);
    capUv[i * 4 + 2] = 1; capUv[i * 4 + 3] = Math.min(1, CAP_W[i] / 0.5);
    if (i < NC - 1) { const a = 2 * i, b = a + 1, c = a + 2, d = a + 3; capIdx.push(a, c, b, b, c, d); }
  }
  // Jawline skirt (11-05): LaPa labels show face skin continuing past the mesh outline on the near jaw of a turned head
  // (median 2–6% of the face width at 132–136, frontal < 2%), a bare strip right beside the darkest shading. The skirt
  // continues the ribbon outward from the outline only (never inside the mesh, so the paint is never doubled), starting at
  // the ribbon's own weight at each landmark and fading out; the skin mask alone decides where it lands.
  const NSK = 7;
  const JAW_SKIRT = [JAW_RIBBON.ids.slice(0, NSK), [323, 361, 288, 397, 365, 379, 378]];
  const JAW_SKIRT_W = JAW_RIBBON.weight.slice(0, NSK).map((v, i) => (i === NSK - 1 ? 0 : v));
  const jawPos = new Float32Array(2 * NSK * 2 * 3);
  // foundSegWarp: where each vertex was (video coordinates, = the shader's suv) in the frame the skin mask was made from.
  const segMesh = new Float32Array(N_MESH * 2), segCap = new Float32Array(NC * 2 * 2), segJaw = new Float32Array(2 * NSK * 2 * 2);
  let segWarpReady = false, segWarpDirty = false;
  // 12-04 (QA AR-VIDEO-01: foundation broken into patches): a segmenter worker mask comes back 0.5-0.7 s after its frame.
  // segPose holds the landmarks / cap / jaw positions of that frame while its result is applied; null = the live ones
  // (the main-thread segmenter answers on the frame being processed).
  let segPose = null;
  function poseSnapshot() {
    return { sx: sx.slice(), sy: sy.slice(), cap: capPos.slice(), jaw: jawPos.slice() };
  }
  function snapSegPos() {
    const X = segPose ? segPose.sx : sx, Y = segPose ? segPose.sy : sy;
    const cap = segPose ? segPose.cap : capPos, jaw = segPose ? segPose.jaw : jawPos;
    for (let i = 0; i < N_MESH; i++) { segMesh[2 * i] = X[i]; segMesh[2 * i + 1] = Y[i]; }
    // cap / jaw positions are clip space of the mirrored display: x = 1 - 2·sx, y = 1 - 2·sy.
    for (let k = 0; k < NC * 2; k++) { segCap[2 * k] = (1 - cap[3 * k]) / 2; segCap[2 * k + 1] = (1 - cap[3 * k + 1]) / 2; }
    for (let k = 0; k < 2 * NSK * 2; k++) { segJaw[2 * k] = (1 - jaw[3 * k]) / 2; segJaw[2 * k + 1] = (1 - jaw[3 * k + 1]) / 2; }
    segWarpReady = true; segWarpDirty = true;
  }
  const jawNrm = new Float32Array(2 * NSK * 2 * 3);
  const jawUv = new Float32Array(2 * NSK * 2 * 2);
  const jawIdx = [];
  for (let side = 0; side < 2; side++) {
    for (let i = 0; i < NSK - 1; i++) { const a = (side * NSK + i) * 2, b = a + 1, c = a + 2, d = a + 3; jawIdx.push(a, c, b, b, c, d); }
  }
  const meshPos = new Float32Array(N_MESH * 3);
  const meshNrm = new Float32Array(N_MESH * 3);
  const scr = new Float32Array(N_MESH * 3);
  // Inner-lip gap (13–14) relative to mouth width (61–291), in landmark space.
  function mouthClosed() {
    const gap = Math.hypot(sx[13] - sx[14], sy[13] - sy[14]);
    const width = Math.hypot(sx[61] - sx[291], sy[61] - sy[291]);
    return width > 1e-4 && gap / width < TUNING.mouthClosedGap;
  }
  // ── Lip thickness: edge widths will follow this person's lips, never an average (6-5-3) ──
  // Outer/inner lip point pairs at the left, centre and right of each lip.
  const LIP_THICK_PAIRS = {
    up: [[37, 82], [0, 13], [267, 312]],
    low: [[84, 87], [17, 14], [314, 317]],
  };
  const lipThick = { up: 0, low: 0, upRatio: 0, lowRatio: 0, upBase: 0, lowBase: 0, uvScale: 0 };
  function meanPairLen(pairs, fx, fy, fz) {
    let s = 0;
    for (const [a, b] of pairs) s += Math.hypot((sx[a] - sx[b]) * fx, (sy[a] - sy[b]) * fy, (sz[a] - sz[b]) * fz);
    return s / pairs.length;
  }
  function uvPairLen(pairs) {
    let s = 0;
    for (const [a, b] of pairs) {
      s += Math.hypot(FACE_UV[2 * a] - FACE_UV[2 * b], FACE_UV[2 * a + 1] - FACE_UV[2 * b + 1]) * TUNING.maskSize;
    }
    return s / pairs.length;
  }
  const UV_LIP_THICK = uvPairLen(LIP_THICK_PAIRS.up) + uvPairLen(LIP_THICK_PAIRS.low);
  function measureLipThickness(W, H) {
    // Screen px (what the edge width is compared with), and that over the 3D mouth width: distance-free,
    // and head yaw does not change it (MediaPipe z is in the same scale as x). Thickness itself stays 2D:
    // the inner lip points sit deeper than the outer ones, so a 3D length hides how thin the lips are.
    lipThick.up = meanPairLen(LIP_THICK_PAIRS.up, W, H, 0);
    lipThick.low = meanPairLen(LIP_THICK_PAIRS.low, W, H, 0);
    const width3d = Math.max(1e-4, Math.hypot((sx[61] - sx[291]) * W, (sy[61] - sy[291]) * H, (sz[61] - sz[291]) * W));
    lipThick.upRatio = lipThick.up / width3d;
    lipThick.lowRatio = lipThick.low / width3d;
    // Screen px per UV-mask px at the lips: how wide the baked edge feather and band really are.
    lipThick.uvScale = (lipThick.up + lipThick.low) / Math.max(1e-4, UV_LIP_THICK);
    // Baseline: closed mouth, roughly frontal (both corners at a similar depth). Smiling or opening
    // stretches the lips thinner, so only this pose defines the person's own thickness. Memory only.
    const frontal = Math.abs(sz[61] - sz[291]) * W < 0.15 * width3d;
    if (mouthClosed() && frontal) {
      const k = lipThick.upBase ? 0.1 : 1;
      lipThick.upBase += k * (lipThick.upRatio - lipThick.upBase);
      lipThick.lowBase += k * (lipThick.lowRatio - lipThick.lowBase);
    }
  }
  // Where the real lip ends, from the camera: walk from each inner lip point out past its outer
  // partner and find the last red-enough sample. 1.0 = the landmark outer line is on the real edge,
  // < 1 = the landmarks sit outside the lip (paint spills onto skin). Corners skipped. Memory only.
  // 60 rays: each outer/inner landmark segment j → j+1 (wrapping) split at 0, 1/3, 2/3, so the edge
  // between the 20 model points comes from the camera, not from the average face's curve.
  const LIP_RAYS = LIPS_OUTER.length * 3;
  const lipEdge = { up: 1, low: 1, samples: 0, t: new Float32Array(LIP_RAYS).fill(1), conf: new Float32Array(LIP_RAYS) };
  const lipPullSm = new Float32Array(LIPS_OUTER.length); // smoothed pull (-) / push (+) of each outer vertex, in lip thickness
  let lipThickSm = 0;
  function rayEnds(r) {
    const j = Math.floor(r / 3), f = (r % 3) / 3, j2 = (j + 1) % LIPS_OUTER.length;
    const o1 = LIPS_OUTER[j], o2 = LIPS_OUTER[j2], n1 = LIPS_INNER[j], n2 = LIPS_INNER[j2];
    return [sx[n1] + f * (sx[n2] - sx[n1]), sy[n1] + f * (sy[n2] - sy[n1]),
            sx[o1] + f * (sx[o2] - sx[o1]), sy[o1] + f * (sy[o2] - sy[o1])];
  }
  const edgeCrop = document.createElement('canvas');
  const edgeCropCtx = edgeCrop.getContext('2d', { willReadFrequently: true });
  function measureLipEdge(W, H) {
    if (light.lipRed - light.skinRed < TUNING.refineMinContrast) return;
    let x0 = 1, y0 = 1, x1 = 0, y1 = 0;
    for (const i of LIPS_OUTER) { x0 = Math.min(x0, sx[i]); x1 = Math.max(x1, sx[i]); y0 = Math.min(y0, sy[i]); y1 = Math.max(y1, sy[i]); }
    const padY = 0.6 * (y1 - y0), padX = (padY * H) / W;
    x0 = clamp(x0 - padX, 0, 1); x1 = clamp(x1 + padX, 0, 1); y0 = clamp(y0 - padY, 0, 1); y1 = clamp(y1 + padY, 0, 1);
    const srcW = (x1 - x0) * W, srcH = (y1 - y0) * H;
    if (srcW < 8 || srcH < 8) return;
    const cw = Math.min(256, Math.round(srcW)), ch = Math.max(1, Math.round((cw * srcH) / srcW));
    if (edgeCrop.width !== cw || edgeCrop.height !== ch) { edgeCrop.width = cw; edgeCrop.height = ch; }
    edgeCropCtx.drawImage(frameSrc || video, x0 * W, y0 * H, srcW, srcH, 0, 0, cw, ch);
    const d = edgeCropCtx.getImageData(0, 0, cw, ch).data;
    // Redness and, for reflections, brightness and saturation of a 3×3 neighbourhood (linear RGB).
    const sampleAt = (nx, ny) => {
      const cx = Math.floor(((nx - x0) / (x1 - x0)) * cw), cy = Math.floor(((ny - y0) / (y1 - y0)) * ch);
      let r = 0, g = 0, b = 0;
      for (let oy = -1; oy <= 1; oy++) for (let ox = -1; ox <= 1; ox++) {
        const k = (clamp(cy + oy, 0, ch - 1) * cw + clamp(cx + ox, 0, cw - 1)) * 4;
        r += toLin(d[k] / 255); g += toLin(d[k + 1] / 255); b += toLin(d[k + 2] / 255);
      }
      const hi = Math.max(r, g, b);
      return { red: (r - g) / (r + g + b + 1e-4), lum: lumOf(r, g, b) / 9, sat: (hi - Math.min(r, g, b)) / Math.max(hi, 1e-4) };
    };
    const mid = light.skinRed + 0.5 * (light.lipRed - light.skinRed);
    // A reflection on the lip is white, not red: inside the landmark lip, a bright desaturated sample
    // continues the lip instead of ending it (skin, even pale skin, stays more saturated than this).
    const isReflection = (s) => s.sat < TUNING.hlSat[0] && s.lum > TUNING.diffuseCap * light.lipMeanLum;
    // One ray per LIP_RAYS entry: t = 0 inner line, 1 landmark outer line. Start past the wet inner
    // lip, stop on a sustained drop below the lip/skin midpoint.
    const found = new Float32Array(LIP_RAYS);
    for (let r = 0; r < LIP_RAYS; r++) {
      const ray = rayEnds(r);
      const step = 1.45 / 40;
      let last = -1, lastV = 0, edge = -1;
      for (let s = 0; s <= 40; s++) {
        const t = 0.15 + s * step;
        const smp = sampleAt(ray[0] + t * (ray[2] - ray[0]), ray[1] + t * (ray[3] - ray[1]));
        const v = t <= 1 && isReflection(smp) ? Math.max(smp.red, mid) : smp.red;
        if (v >= mid) { last = t; lastV = v; edge = -1; }
        else if (last >= 0) {
          // Sub-step: where the redness crosses the midpoint between the last lip and first skin sample.
          if (edge < 0 && t - last < step * 1.5) edge = last + step * clamp((lastV - mid) / Math.max(1e-4, lastV - v), 0, 1);
          if (t - last > 0.12) break;
        }
      }
      found[r] = last > 0 ? (edge > 0 ? edge : last) : -1;
    }
    // Outliers: a ray far from the median of its 4 neighbours (glare, teeth, beard) is skipped this time.
    const first = lipEdge.samples++ === 0;
    const k = first ? 1 : TUNING.lightSmoothing;
    for (let r = 0; r < LIP_RAYS; r++) {
      const near = [-2, -1, 1, 2].map((d) => found[(r + d + LIP_RAYS) % LIP_RAYS]).filter((v) => v > 0).sort((p, q) => p - q);
      const med = near.length ? near[near.length >> 1] : -1;
      const ok = found[r] > 0 && (med < 0 || Math.abs(found[r] - med) < TUNING.lipRayOutlier);
      if (ok) lipEdge.t[r] = first || lipEdge.conf[r] === 0 ? found[r] : lipEdge.t[r] + k * (found[r] - lipEdge.t[r]);
      lipEdge.conf[r] += k * ((ok ? 1 : 0) - lipEdge.conf[r]);
    }
    // Summary per lip, corners excluded: upper = segments 1..8, lower = 11..18.
    const pick = (a, b) => trimmedMean(Array.from({ length: (b - a + 1) * 3 }, (_, i) => a * 3 + i)
      .filter((r) => lipEdge.conf[r] > 0.5).map((r) => lipEdge.t[r]));
    const up = pick(1, 8), low = pick(11, 18);
    if (up !== null) lipEdge.up = up;
    if (low !== null) lipEdge.low = low;
  }
  // Open mouth: where the lip really ends toward the mouth, per inner point. Walk from inside the lip (t < 0, toward its
  // outer partner) past the inner landmark into the mouth (t > 0) and keep the last lip-red, not-dark sample before two
  // non-lip ones in a row (teeth, the dark mouth; a lip reflection is shorter). t is a share of the lip thickness there:
  // negative = the landmark already lies on the teeth. Memory only.
  const lipInner = { t: new Float32Array(LIPS_INNER.length), conf: new Float32Array(LIPS_INNER.length), at: 0 };
  function measureLipInner(W, H, now) {
    if (mouthClosed()) { lipInner.conf.fill(0); return; }
    if (now - lipInner.at < TUNING.lipInnerEveryMs) return;
    lipInner.at = now;
    if (light.lipRed - light.skinRed < TUNING.refineMinContrast) return;
    let x0 = 1, y0 = 1, x1 = 0, y1 = 0;
    for (const i of LIPS_OUTER) { x0 = Math.min(x0, sx[i]); x1 = Math.max(x1, sx[i]); y0 = Math.min(y0, sy[i]); y1 = Math.max(y1, sy[i]); }
    x0 = clamp(x0, 0, 1); x1 = clamp(x1, 0, 1); y0 = clamp(y0, 0, 1); y1 = clamp(y1, 0, 1);
    const srcW = (x1 - x0) * W, srcH = (y1 - y0) * H;
    if (srcW < 8 || srcH < 8) return;
    const cw = Math.min(192, Math.round(srcW)), ch = Math.max(1, Math.round((cw * srcH) / srcW));
    if (edgeCrop.width !== cw || edgeCrop.height !== ch) { edgeCrop.width = cw; edgeCrop.height = ch; }
    edgeCropCtx.drawImage(frameSrc || video, x0 * W, y0 * H, srcW, srcH, 0, 0, cw, ch);
    const d = edgeCropCtx.getImageData(0, 0, cw, ch).data;
    const sampleAt = (nx, ny) => {
      const cx = clamp(Math.floor(((nx - x0) / (x1 - x0)) * cw), 0, cw - 1), cy = clamp(Math.floor(((ny - y0) / (y1 - y0)) * ch), 0, ch - 1);
      const k = (cy * cw + cx) * 4;
      const r = toLin(d[k] / 255), g = toLin(d[k + 1] / 255), b = toLin(d[k + 2] / 255);
      return { red: (r - g) / (r + g + b + 1e-4), lum: lumOf(r, g, b) };
    };
    const mid = light.skinRed + 0.5 * (light.lipRed - light.skinRed);
    const dark = TUNING.teethDark * light.lipMeanLum;
    const maxT = TUNING.innerInset[1], step = 0.025;
    for (let j = 0; j < LIPS_INNER.length; j++) {
      if (j % 10 === 0) continue;
      const n = LIPS_INNER[j], o = LIPS_OUTER[j];
      const dx = sx[n] - sx[o], dy = sy[n] - sy[o];
      let last = null, miss = 0;
      for (let t = -0.3; t <= maxT + 1e-6; t += step) {
        const s = sampleAt(sx[n] + t * dx, sy[n] + t * dy);
        if (s.red >= mid && s.lum > dark) { last = t; miss = 0; }
        else if (last !== null && ++miss >= 2) break;
      }
      const ok = last !== null;
      // Never a negative inset: that would pull the hole onto the teeth. Miss → the openness floor.
      const found = ok ? clamp(last, TUNING.innerInset[0], maxT) : TUNING.innerInset[0];
      const k = lipInner.conf[j] > 0 ? 0.5 : 1;
      if (ok) lipInner.t[j] = k === 1 ? found : lipInner.t[j] + k * (found - lipInner.t[j]);
      lipInner.conf[j] += 0.5 * ((ok ? 1 : 0) - lipInner.conf[j]);
    }
  }
  // Lip outline in screen space, redrawn every frame from the smoothed landmarks: a curve through the
  // outer points with sharp mouth corners, minus the inner curve when the mouth is open. Drawn on the
  // screen it never bends at mesh triangle edges (10-25 close-ups: kinks, beak corners). White on an
  // opaque black crop; the shader reads it in video coordinates (suv). Memory only.
  // (A2, the camera-measured outline, was removed: on 200 LaPa faces it matched the lip worse than the
  // landmarks, IoU 0.703 vs 0.736, and on device it grew onto warm, reddish skin.)
  const outlineCanvas = document.createElement('canvas');
  const outlineCtx = outlineCanvas.getContext('2d');
  // Lip form field: the form channel drawn small and blurred by a share of the lip thickness, so the
  // shader reads a smooth round (a few-tap ring left contour stripes inside the lips).
  const formCanvas = document.createElement('canvas');
  const formCtx = formCanvas.getContext('2d', { willReadFrequently: true });
  let formImg = null;
  const formStep = [0, 0];
  function drawLipForm(srcW, srcH) {
    const fw = Math.max(8, Math.min(TUNING.formFieldPx, Math.ceil(outlineCanvas.width / 3)));
    const fh = Math.max(4, Math.round((fw * outlineCanvas.height) / outlineCanvas.width));
    if (formCanvas.width !== fw || formCanvas.height !== fh) { formCanvas.width = fw; formCanvas.height = fh; formImg = null; }
    formCtx.drawImage(outlineCanvas, 0, 0, fw, fh);
    const d = formCtx.getImageData(0, 0, fw, fh).data;
    const g = new Float32Array(fw * fh);
    for (let i = 0; i < fw * fh; i++) g[i] = d[i * 4 + 1] / 255;
    const thickPx = 0.5 * (lipThick.up + lipThick.low) * (fw / srcW);
    const r = Math.max(1, Math.round((TUNING.formReach * thickPx) / 2));
    const h = boxBlurRect(g, fw, fh, r);
    if (!formImg) formImg = formCtx.createImageData(fw, fh);
    const o = formImg.data;
    for (let i = 0; i < fw * fh; i++) { const v = Math.round(clamp01(h[i]) * 255); o[i * 4] = v; o[i * 4 + 1] = v; o[i * 4 + 2] = v; o[i * 4 + 3] = 255; }
    formCtx.putImageData(formImg, 0, 0);
    // One field texel in video coordinates, and how far (texels) the field rises from 0 to 1.
    formStep[0] = srcW / fw; formStep[1] = 2 * r + 1;
  }
  const outlineRect = [0, 0, 1, 1];
  const innerRingPx = new Float32Array(40); // the drawn inner lip ring, video px (teeth test)
  // Ring positions that stay put while smoothing: mouth corners (both rings) and the Cupid's bow (outer).
  const OUTER_FIXED = [0, 4, 5, 6, 10];
  const INNER_FIXED = [0, 10];
  // inset: move each point this share of the way from its partner ring, away from it (inner ring →
  // into the mouth).
  function lipRing(ids, fixed, W, H, partner, inset) {
    let p = ids.map((i, j) => {
      const k = partner ? (Array.isArray(inset) ? inset[j] : inset) : 0, q = partner ? partner[j] : i;
      return [(sx[i] + k * (sx[i] - sx[q])) * W, (sy[i] + k * (sy[i] - sy[q])) * H];
    });
    const n = p.length, k = TUNING.lipOutlineSmooth;
    // Taubin λ|μ: removes landmark zigzag without shrinking the lip.
    for (const w of [k, -1.06 * k]) {
      p = p.map((q, i) => {
        if (fixed.includes(i)) return q;
        const a = p[(i - 1 + n) % n], b = p[(i + 1) % n];
        return [q[0] + w * ((a[0] + b[0]) / 2 - q[0]), q[1] + w * ((a[1] + b[1]) / 2 - q[1])];
      });
    }
    return p;
  }
  // Cubic curve through the ring; at corner points (index 0 and 10) the tangent is 0, so they stay sharp.
  function ringPath(c, p, map) {
    const n = p.length;
    const tan = (i) => {
      if (i % 10 === 0) return [0, 0];
      const a = p[(i - 1 + n) % n], b = p[(i + 1) % n];
      return [(b[0] - a[0]) / 6, (b[1] - a[1]) / 6];
    };
    const q0 = map(p[0]);
    c.moveTo(q0[0], q0[1]);
    for (let i = 0; i < n; i++) {
      const j = (i + 1) % n, ti = tan(i), tj = tan(j);
      const c1 = map([p[i][0] + ti[0], p[i][1] + ti[1]]), c2 = map([p[j][0] - tj[0], p[j][1] - tj[1]]), e = map(p[j]);
      c.bezierCurveTo(c1[0], c1[1], c2[0], c2[1], e[0], e[1]);
    }
    c.closePath();
  }
  // Overlip (retro / semi gal look): the outer ring pushed outward from the lip centre by the overlip share of the
  // mouth width, smoothly to zero at the corners, with the Cupid's-bow peaks (landmarks 37, 267 and their
  // neighbours) drawn further up by the peak-overdraw share. Shrinks as the mouth opens so it never reaches the
  // teeth. The base ring stays in the outline's B channel: the band between the two is skin.
  function overlipRing(base, shape) {
    const over = shape && shape.overlip > 0 ? shape.overlip : 0;
    const peak = shape && shape.peakOverdraw > 0 ? shape.peakOverdraw : 0;
    if (!over && !peak) return base;
    const mouthW = dist(base[0], base[10]);
    const open = Math.hypot(sx[13] - sx[14], sy[13] - sy[14]) / Math.max(1e-4, Math.hypot(sx[61] - sx[291], sy[61] - sy[291]));
    const f = 1 - TUNING.overlipOpenReduce * clamp((open - 0.12) / 0.35, 0, 1);
    const ctr = centroid(base);
    const ul = dist(base[5], base[15]) || 1;
    const up = [(base[5][0] - base[15][0]) / ul, (base[5][1] - base[15][1]) / ul];
    return base.map((q, i) => {
      if (i === 0 || i === 10) return q;
      const dx = q[0] - ctr[0], dy = q[1] - ctr[1], len = Math.hypot(dx, dy) || 1;
      const off = over * mouthW * Math.sin((Math.PI * (i % 10)) / 10) * f;
      const pk = i === 4 || i === 6 ? 1 : i === 3 || i === 7 ? 0.5 : 0;
      return [q[0] + (dx / len) * off + up[0] * peak * mouthW * pk * f, q[1] + (dy / len) * off + up[1] * peak * mouthW * pk * f];
    });
  }
  // Upper lip: per outer landmark j (2..8, corners and their neighbours excluded) how far the camera edge lies beyond the landmark
  // line (share of the lip thickness). Needs 2 of the 3 rays around the landmark to see an edge beyond it; their median, smoothed 1-4-1.
  function lipEdgePush() {
    const n = LIPS_OUTER.length, raw = new Float32Array(n), out = new Float32Array(n);
    if (!(TUNING.lipEdgePushUp > 0)) return out;
    for (let j = 2; j <= 8; j++) {
      const v = [];
      for (let r = 3 * j - 1; r <= 3 * j + 1; r++) {
        const t = lipEdge.t[r];
        if (lipEdge.conf[r] > 0.5 && t > 1 && t < TUNING.lipEdgePushValid) v.push((t - 1) * clamp((lipEdge.conf[r] - 0.5) / 0.3, 0, 1));
      }
      if (v.length >= 2) { v.sort((a, b) => a - b); raw[j] = v[v.length >> 1]; }
    }
    for (let j = 2; j <= 8; j++) out[j] = Math.min(TUNING.lipEdgePushUp, (raw[j - 1] + 4 * raw[j] + raw[j + 1]) / 6);
    return out;
  }
  // Outer ring index j: 0 and 10 are the mouth corners, 1..9 the upper lip, 11..19 the lower lip.
  // lipUpperGrow: one share per upper point j = 1..9, or one number for all of them.
  const upperGrowTarget = (j) => {
    if (j < 1 || j > 9) return 0;
    const g = TUNING.lipUpperGrow;
    return (Array.isArray(g) ? g[j - 1] : g) || 0;
  };
  // Start wide, then settle (11-26, user): a newly found face starts at lipUpperGrowStart so the first frames are never short
  // of the lip, and each upper point moves to its lipUpperGrow once the camera edge rays around it are confident (the line is
  // then also fitted by lipEdgePull / push); with no confident edge it still settles, 4 times slower.
  // Linear, lipUpperGrowSettleS seconds for the whole way. -1 = not started (reset when the face is lost).
  const lipGrowSm = new Float32Array(LIPS_OUTER.length).fill(-1);
  let lipGrowAt = 0;
  function settleUpperGrow() {
    const now = performance.now();
    const dt = lipGrowAt ? Math.min(0.1, (now - lipGrowAt) / 1000) : 0;
    lipGrowAt = now;
    const start = TUNING.lipUpperGrowStart || 0;
    for (let j = 1; j <= 9; j++) {
      const target = upperGrowTarget(j);
      if (lipGrowSm[j] < 0) lipGrowSm[j] = Math.max(start, target);
      let c = 0;
      for (let r = 3 * j - 1; r <= 3 * j + 1; r++) c += lipEdge.conf[r] / 3;
      // No confident edge (dark room, low lip/skin contrast, the corner rays): settle 4 times slower instead of staying wide.
      const rate = c >= 0.5 ? 1 : 0.25;
      const step = rate * (Math.abs(start - target) || 0.05) * dt / Math.max(0.1, TUNING.lipUpperGrowSettleS || 1.5);
      lipGrowSm[j] += clamp(target - lipGrowSm[j], -step, step);
    }
  }
  const upperGrow = (j) => (j >= 1 && j <= 9 && lipGrowSm[j] >= 0 ? lipGrowSm[j] : upperGrowTarget(j));
  // Look lip wet band follow (TUNING.lookGlossFollow): rest mouth normal of this face (mean of its first frames) and the
  // smoothed shift in lip-local units. Reset when the face is lost.
  const lookGloss = { bx: 0, by: 0, n: 0, sx: 0, sy: 0 };
  function lookGlossShift(ax, ay) {
    const g = TUNING.lookGlossFollow;
    if (!g) return [0, 0];
    if (lookGloss.n < g.baseFrames) {
      lookGloss.n++;
      lookGloss.bx += (mouthN[0] - lookGloss.bx) / lookGloss.n;
      lookGloss.by += (mouthN[1] - lookGloss.by) / lookGloss.n;
    }
    // A round lip shows its highlight where the surface faces the camera: R (z - n) from the centre, so the spot moves against
    // the normal's change. mouthN is in the mirrored screen frame (x = -video x, y = -video y), so in video pixels the shift
    // points along +(mouthN - rest).
    const vx = mouthN[0] - lookGloss.bx, vy = mouthN[1] - lookGloss.by;
    let dx = -ay, dy = ax;
    if (dy < 0) { dx = -dx; dy = -dy; }
    const tx = clamp((vx * ax + vy * ay) * g.x, -g.max[0], g.max[0]);
    const ty = clamp((vx * dx + vy * dy) * g.y, -g.max[1], g.max[1]);
    lookGloss.sx += g.smooth * (tx - lookGloss.sx);
    lookGloss.sy += g.smooth * (ty - lookGloss.sy);
    return [lookGloss.sx, lookGloss.sy];
  }
  function growCorners(ring) {
    const g = TUNING.lipCornerGrow || 0;
    if (!(g > 0)) return ring;
    const a = ring[0], b = ring[10], d = [g * (a[0] - b[0]), g * (a[1] - b[1])];
    // +1 toward corner 0's side, -1 toward corner 10's side; neighbours of a corner move half as far.
    const w = (i) => (i === 0 || i === 10 ? 1 : i === 1 || i === 9 || i === 11 || i === 19 ? 0.5 : 0) * (i === 0 || i === 1 || i === 19 ? 1 : -1);
    return ring.map((q, i) => [q[0] + w(i) * d[0], q[1] + w(i) * d[1]]);
  }
  function drawLipOutline(W, H, shape) {
    let base;
    settleUpperGrow();
    if (TUNING.lipEdgePull) {
      const push = lipEdgePush();
      const pull = LIPS_OUTER.map((_, j) => {
        const r = 3 * j, t = lipEdge.t[r];
        let target;
        if (push[j] > 0) target = push[j];
        else target = j % 10 === 0 || t >= 1 ? 0 : -Math.min(1 - t, TUNING.lipEdgePullMax) * clamp((lipEdge.conf[r] - 0.35) / 0.3, 0, 1);
        // Slow, step-capped move toward the target: a vertex no longer jumps when its camera evidence flickers.
        const k = TUNING.lipEdgePullSmooth, cap = TUNING.lipEdgeStepMax;
        lipPullSm[j] += clamp(k * (target - lipPullSm[j]), -cap, cap);
        return lipPullSm[j] + upperGrow(j);
      });
      base = lipRing(LIPS_OUTER, OUTER_FIXED, W, H, LIPS_INNER, pull);
    } else {
      base = lipRing(LIPS_OUTER, OUTER_FIXED, W, H, LIPS_INNER, LIPS_OUTER.map((_, j) => upperGrow(j)));
    }
    base = growCorners(base);
    const outer = overlipRing(base, shape);
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const q of outer) { x0 = Math.min(x0, q[0]); x1 = Math.max(x1, q[0]); y0 = Math.min(y0, q[1]); y1 = Math.max(y1, q[1]); }
    const pad = 0.08 * (x1 - x0) + 4;
    x0 -= pad; x1 += pad; y0 -= pad; y1 += pad;
    const srcW = x1 - x0, srcH = y1 - y0;
    if (srcW < 8 || srcH < 4) return false;
    const cw = Math.min(TUNING.lipOutlinePx, Math.ceil(srcW)), ch = Math.max(4, Math.ceil((cw * srcH) / srcW));
    if (outlineCanvas.width !== cw || outlineCanvas.height !== ch) { outlineCanvas.width = cw; outlineCanvas.height = ch; }
    const map = (q) => [((q[0] - x0) / srcW) * cw, ((q[1] - y0) / srcH) * ch];
    // R = where to paint, G = lip form (upper and lower lip as separate bodies).
    const c = outlineCtx;
    c.fillStyle = '#000';
    c.fillRect(0, 0, cw, ch);
    c.fillStyle = '#ff0';
    c.beginPath(); ringPath(c, outer, map); c.fill();
    c.globalCompositeOperation = 'lighter';
    c.fillStyle = '#00f';
    c.beginPath(); ringPath(c, base, map); c.fill();
    c.globalCompositeOperation = 'source-over';
    // The landmark inner line sits short of the wet inner lip on open mouths: 13% of the real lip
    // (LaPa, 1,132 open mouths) lay inside it, unpainted. Best shift by openness (gap / width):
    // < 0.2 → 0.15 (IoU 0.698 → 0.717), 0.2–0.5 → 0.15–0.2 (0.647 → 0.683), wider → 0.2 (n = 25).
    // Rendered on 200 phone-size faces, 0.15 on slightly open mouths painted teeth (IoU 0.624 → 0.615):
    // start small and grow with the opening.
    const open = Math.hypot(sx[13] - sx[14], sy[13] - sy[14]) / Math.max(1e-4, Math.hypot(sx[61] - sx[291], sy[61] - sy[291]));
    const s = clamp((open - 0.1) / 0.4, 0, 1);
    const inset = TUNING.innerInset[0] + (TUNING.innerInset[1] - TUNING.innerInset[0]) * s * s * (3 - 2 * s);
    const fixedInset = mouthClosed() ? 0 : inset;
    const inner = lipRing(LIPS_INNER, INNER_FIXED, W, H, LIPS_OUTER, TUNING.lipInnerMeasure && !mouthClosed()
      ? LIPS_INNER.map((_, j) => Math.max(fixedInset, lipInner.conf[j] >= 0.5 ? lipInner.t[j] : fixedInset)) : fixedInset);
    for (let i = 0; i < 20; i++) { innerRingPx[2 * i] = inner[i][0]; innerRingPx[2 * i + 1] = inner[i][1]; }
    if (!mouthClosed()) {
      // Open mouth: the inner curve is a hole (teeth, tongue) in both.
      c.fillStyle = '#000';
      c.beginPath(); ringPath(c, inner, map); c.fill();
    } else {
      // Closed: the thin gap is painted, but the form splits there so each lip keeps its own round.
      c.strokeStyle = '#f0f'; // B stays 1: the gap is lip, not the skin band of an overlip
      c.lineWidth = Math.max(1, TUNING.seamPx * 0.5 * (lipThick.up + lipThick.low) * (cw / srcW));
      c.lineJoin = 'round';
      c.beginPath(); ringPath(c, inner, map); c.stroke();
    }
    outlineRect[0] = x0 / W; outlineRect[1] = y0 / H; outlineRect[2] = srcW / W; outlineRect[3] = srcH / H;
    if (TUNING.lipForm) drawLipForm(srcW, srcH);
    // G is read only by drawLipForm above; after it, G becomes the band along the inner line where the shader may
    // take teeth and the dark mouth out of the paint (tested nowhere else: a lip reflection looks the same).
    if (TUNING.lipTeethGuard) {
      c.globalCompositeOperation = 'multiply';
      c.fillStyle = '#f0f';
      c.fillRect(0, 0, cw, ch);
      c.globalCompositeOperation = 'source-over';
    }
    if (TUNING.lipTeethGuard && !mouthClosed()) {
      const thick = 0.5 * (lipThick.up + lipThick.low);
      const land = lipRing(LIPS_INNER, INNER_FIXED, W, H);
      c.globalCompositeOperation = 'lighter';
      c.strokeStyle = '#0f0';
      c.lineJoin = 'round';
      c.lineWidth = Math.max(1, 2 * (TUNING.innerInset[1] * thick + TUNING.teethBandPx) * (cw / srcW));
      c.beginPath(); ringPath(c, land, map); c.stroke();
      c.globalCompositeOperation = 'source-over';
    }
    return true;
  }
  // ── Eyeliner and mascara: screen-space eye canvas (R = liner, G = mascara), redrawn each frame ──
  // Upper lid outer → inner corner, lower lid outer → inner, and the brow (which side is "up").
  const EYE_LINES = [
    { upper: [33, 246, 161, 160, 159, 158, 157, 173, 133], lower: [33, 7, 163, 144, 145, 153, 154, 155, 133], brow: [70, 63, 105, 66, 107], center: 159 },
    { upper: [263, 466, 388, 387, 386, 385, 384, 398, 362], lower: [263, 249, 390, 373, 374, 380, 381, 382, 362], brow: [300, 293, 334, 296, 336], center: 386 },
  ];
  // The mesh has holes for the eyes; these fans cover them so lashes can overhang the eye opening.
  const EYE_HOLE_TRIANGLES = [];
  for (const e of EYES) for (let j = 1; j < e.contour.length - 1; j++) EYE_HOLE_TRIANGLES.push(e.contour[0], e.contour[j], e.contour[j + 1]);
  const eyeCanvas = document.createElement('canvas');
  const eyeCtx = eyeCanvas.getContext('2d');
  const browCanvas = document.createElement('canvas');
  const browCtx = browCanvas.getContext('2d');
  const eyeRect = [0, 0, 1, 1];
  // Deterministic per-strand jitter: the same lash keeps its length and angle every frame.
  function seeded(i) { const x = Math.sin(i * 12.9898 + 4.1) * 43758.5453; return x - Math.floor(x); }
  // Brow reference points for the shader (normalized video coordinates): six bare-skin samples per brow
  // (three just below the lower line toward the lid, three above the upper line on the forehead), the head
  // and tail, and the mean brow height in pixels. Landmarks only; no camera read here.
  const browSkin = new Float32Array(24), browHead = new Float32Array(4), browTail = new Float32Array(4);
  const browUp = new Float32Array(4); // per brow: UV step of one brow-height toward the forehead (bang continuity)
  function browGuides(W, H) {
    let height = 0;
    const P = (i) => [sx[i] * W, sy[i] * H];
    for (let k = 0; k < 2; k++) {
      const lower = EYES[k].brow.map(P), upper = EYE_LINES[k].brow.map(P);
      const head = lower[lower.length - 1], tail = lower[0];
      const ax = [tail[0] - head[0], tail[1] - head[1]];
      const al = Math.hypot(ax[0], ax[1]) || 1;
      let nU = [-ax[1] / al, ax[0] / al];
      const lowC = centroid(lower), upC = centroid(upper);
      if (nU[0] * (upC[0] - lowC[0]) + nU[1] * (upC[1] - lowC[1]) < 0) nU = [-nU[0], -nU[1]];
      const bH = Math.abs((upC[0] - lowC[0]) * nU[0] + (upC[1] - lowC[1]) * nU[1]) || al * 0.12;
      for (let j = 0; j < 3; j++) {
        const lo = lower[j + 1], up = upper[j + 1];
        const b = k * 12 + j * 2, a = k * 12 + 6 + j * 2;
        browSkin[b] = (lo[0] - nU[0] * 0.7 * bH) / W; browSkin[b + 1] = (lo[1] - nU[1] * 0.7 * bH) / H;
        browSkin[a] = (up[0] + nU[0] * 0.6 * bH) / W; browSkin[a + 1] = (up[1] + nU[1] * 0.6 * bH) / H;
      }
      browHead[k * 2] = head[0] / W; browHead[k * 2 + 1] = head[1] / H;
      browTail[k * 2] = tail[0] / W; browTail[k * 2 + 1] = tail[1] / H;
      browUp[k * 2] = (nU[0] * bH) / W; browUp[k * 2 + 1] = (nU[1] * bH) / H;
      height += bH / 2;
    }
    return { skin: browSkin, head: browHead, tail: browTail, up: browUp, height };
  }
  // ── Lid fit: find the lash line in the camera pixels of each eye (offsets from the lid points, eye widths) ──
  const lidCanvas = document.createElement('canvas');
  const lidCtx = lidCanvas.getContext('2d', { willReadFrequently: true });
  let lidLum = new Float32Array(128 * 128);
  function newLidSide() {
    return { x: new Float32Array(9), dx: new Float32Array(9), conf: new Float32Array(9), ready: false, active: false, offS: 0, measured: false };
  }
  const lidFit = [{ up: newLidSide(), low: newLidSide(), t: 0 }, { up: newLidSide(), low: newLidSide(), t: 0 }];
  const lidHud = ['-', '-'];
  let lidFitMs = 0;
  function resetLidFit() { for (const f of lidFit) { f.up.ready = false; f.low.ready = false; f.up.measured = false; f.low.measured = false; f.t = 0; } }
  // Luminance (0..255) of the crop around one eye; the crop is read from the video frame once per eye per frame.
  function readEyeCrop(pts, eyeW, W, H) {
    const L = TUNING.lidFit;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const q of pts) { x0 = Math.min(x0, q[0]); x1 = Math.max(x1, q[0]); y0 = Math.min(y0, q[1]); y1 = Math.max(y1, q[1]); }
    const pad = (L.span + L.tangent + 0.04) * eyeW;
    x0 = Math.max(0, x0 - pad); y0 = Math.max(0, y0 - pad); x1 = Math.min(W, x1 + pad); y1 = Math.min(H, y1 + pad);
    const sw = x1 - x0, sh = y1 - y0;
    if (sw < 8 || sh < 4) return null;
    const cw = Math.min(L.cropPx, Math.ceil(sw)), ch = Math.max(4, Math.ceil((cw * sh) / sw));
    if (lidCanvas.width !== cw || lidCanvas.height !== ch) { lidCanvas.width = cw; lidCanvas.height = ch; }
    lidCtx.drawImage(frameSrc || video, x0, y0, sw, sh, 0, 0, cw, ch);
    const data = lidCtx.getImageData(0, 0, cw, ch).data;
    if (lidLum.length < cw * ch) lidLum = new Float32Array(cw * ch);
    for (let i = 0, n = cw * ch; i < n; i++) lidLum[i] = 0.2126 * data[i * 4] + 0.7152 * data[i * 4 + 1] + 0.0722 * data[i * 4 + 2];
    return { cw, ch, x0, y0, k: cw / sw };
  }
  function cropLum(c, x, y) {
    const u = (x - c.x0) * c.k - 0.5, v = (y - c.y0) * c.k - 0.5;
    const i = Math.floor(u), j = Math.floor(v), fu = u - i, fv = v - j;
    const at = (a, b) => lidLum[clamp(b, 0, c.ch - 1) * c.cw + clamp(a, 0, c.cw - 1)];
    return (at(i, j) * (1 - fu) + at(i + 1, j) * fu) * (1 - fv) + (at(i, j + 1) * (1 - fu) + at(i + 1, j + 1) * fu) * fv;
  }
  // One side of one eye. For every lid point: read the brightness along the outward normal and take the strongest
  // edge inside [lo, hi]. Upper line (rise = true): dark to bright going up, the top of the dark iris / lash band where
  // the lid skin starts (measured on LaPa: at the eye centre the iris is dark right below the lid point). Lower line:
  // bright to dark going down, where the sclera ends. Weak edges get a low confidence. Offsets are blended with the
  // neighbours and a prior, then One Euro filtered. enabled = false keeps the last measured line for holdS (11-07: a
  // turned head used to drop back to the prior, which floats above a hooded lid), then eases back to the prior.
  function fitLidSide(side, pts, outDir, eyeW, crop, enabled, prior, lo, hi, trust, dt, rise) {
    const L = TUNING.lidFit, n = pts.length, M = L.samples;
    if (enabled && crop) side.offS = 0;
    else {
      side.offS += dt;
      if (side.ready && side.measured && side.offS < L.holdS) { side.active = false; side.conf.fill(0); return side.x; }
    }
    const raw = new Float32Array(n), conf = new Float32Array(n), prof = new Float32Array(M);
    if (enabled && crop) {
      for (let i = 1; i < n - 1; i++) {
        const a = pts[i - 1], b = pts[i + 1];
        let tx = b[0] - a[0], ty = b[1] - a[1];
        const tl = Math.hypot(tx, ty) || 1;
        tx /= tl; ty /= tl;
        let nx = -ty, ny = tx;
        if (nx * outDir[0] + ny * outDir[1] < 0) { nx = -nx; ny = -ny; }
        let mean = 0;
        for (let j = 0; j < M; j++) {
          const t = (j / (M - 1) * 2 - 1) * L.span * eyeW;
          let acc = 0;
          for (let q = -1; q <= 1; q++) {
            acc += cropLum(crop, pts[i][0] + nx * t + tx * q * L.tangent * eyeW, pts[i][1] + ny * t + ty * q * L.tangent * eyeW);
          }
          prof[j] = acc / 3;
          mean += prof[j] / M;
        }
        const half = 0.5 * L.span / (M - 1);
        let best = -1, bestDrop = 0;
        for (let j = 2; j < M - 2; j++) {
          const t = (j / (M - 1) * 2 - 1) * L.span;
          if (t < lo - half || t > hi + half) continue;
          const step = ((prof[j + 2] - prof[j - 2]) / 2) * (rise ? 1 : -1); // positive along the wanted edge
          if (step > bestDrop) { bestDrop = step; best = j; }
        }
        if (best >= 0) {
          raw[i] = clamp((best / (M - 1) * 2 - 1) * L.span, lo, hi);
          conf[i] = trust * clamp((bestDrop / Math.max(mean, 20) - L.minDrop) / (L.fullDrop - L.minDrop), 0, 1);
        }
      }
    }
    // Blend with the neighbours (1, 2, 1) and the prior; the corners (conf 0) lean on the neighbour and the prior.
    const target = new Float32Array(n);
    for (let i = 0; i < n; i++) {
      let num = L.priorWeight * prior, den = L.priorWeight;
      for (let o = -1; o <= 1; o++) {
        const j = i + o;
        if (j < 0 || j >= n) continue;
        const w = (o === 0 ? 2 : 1) * conf[j];
        num += w * raw[j]; den += w;
      }
      target[i] = clamp(num / den, lo, hi);
    }
    const stale = !side.ready || dt > L.staleS;
    const dts = clamp(dt, 1 / 120, 0.25);
    for (let i = 0; i < n; i++) {
      side.conf[i] = conf[i];
      if (stale) { side.x[i] = target[i]; side.dx[i] = 0; continue; }
      const dxr = (target[i] - side.x[i]) / dts;
      side.dx[i] += euroAlpha(L.dCutoff, dts) * (dxr - side.dx[i]);
      side.x[i] += euroAlpha(L.minCutoff + L.beta * Math.abs(side.dx[i]), dts) * (target[i] - side.x[i]);
    }
    side.ready = true;
    side.active = enabled && !!crop;
    let confSum = 0;
    for (let i = 0; i < n; i++) confSum += conf[i];
    if (side.active && confSum / n > 0.15) side.measured = true;   // a real edge was read (not just the prior)
    return side.x;
  }
  // Moves the 9 upper and 9 lower lid points to the camera's lash line. Returns new arrays; the landmarks stay put.
  function fitLidLine(ek, e, upRaw, lowRaw, eyeW, nUp, fade, W, H, now) {
    const L = TUNING.lidFit, f = lidFit[ek], t0 = performance.now();
    const gap = dist(lerp(upRaw[3], upRaw[5], 0.5), lerp(lowRaw[3], lowRaw[5], 0.5)) / eyeW;
    const facing = meshNrm[e.center * 3 + 2];
    const enabled = eyeW >= L.minEyePx && gap >= L.blinkGap && facing >= L.faceZ && fade > 0;
    const dt = f.t ? (now - f.t) / 1000 : 1;
    f.t = now;
    const crop = enabled ? readEyeCrop(upRaw.concat(lowRaw), eyeW, W, H) : null;
    const dUp = fitLidSide(f.up, upRaw, nUp, eyeW, crop, enabled, L.d0, L.lo, L.hi, 1, dt, true);
    const dLow = fitLidSide(f.low, lowRaw, [-nUp[0], -nUp[1]], eyeW, crop, enabled, L.lowD0, L.lowLo, L.lowHi, L.lowTrust, dt, false);
    const move = (pts, d, sign) => pts.map((q, i) => {
      const a = pts[Math.max(0, i - 1)], b = pts[Math.min(pts.length - 1, i + 1)];
      const tx = b[0] - a[0], ty = b[1] - a[1];
      const tl = Math.hypot(tx, ty) || 1;
      let nx = -ty / tl, ny = tx / tl;
      if (nx * nUp[0] + ny * nUp[1] < 0) { nx = -nx; ny = -ny; }
      return [q[0] + sign * nx * d[i] * eyeW, q[1] + sign * ny * d[i] * eyeW];
    });
    let mu = 0, mc = 0;
    for (let i = 0; i < 9; i++) { mu += dUp[i] / 9; mc += f.up.conf[i] / 9; }
    lidHud[ek] = (f.up.active ? 'read' : 'prior') + ' d ' + mu.toFixed(3) + ' conf ' + mc.toFixed(2);
    lidFitMs = 0.9 * lidFitMs + 0.1 * (performance.now() - t0);
    return { up: move(upRaw, dUp, 1), low: move(lowRaw, dLow, -1) };
  }
  // Lid sparkle, per frame: screen pixels per UV unit across the eyes (cells stay fixed to the face; only the grain
  // radius follows this) and how open the lids are (0 = closed). Both eyes share one value; they blink together.
  const lidSparkle = { pxPerUv: 0, open: 1 };
  function lidSparkleState(W, H) {
    const [g0, g1] = TUNING.lidOpenGap;
    const P = (i) => [sx[i] * W, sy[i] * H];
    const U = (i) => [FACE_UV[2 * i], FACE_UV[2 * i + 1]];
    let px = 0, n = 0, open = 1;
    for (const e of EYE_LINES) {
      const a = e.upper[0], b = e.upper[e.upper.length - 1];
      const w = dist(P(a), P(b)), wuv = dist(U(a), U(b));
      if (w < 4 || wuv < 1e-4) continue;
      px += w / wuv; n++;
      const gap = dist(lerp(P(e.upper[3]), P(e.upper[5]), 0.5), lerp(P(e.lower[3]), P(e.lower[5]), 0.5)) / w;
      open = Math.min(open, clamp01((gap - g0) / (g1 - g0)));
    }
    if (n) lidSparkle.pxPerUv = lidSparkle.pxPerUv ? 0.8 * lidSparkle.pxPerUv + 0.2 * px / n : px / n;
    lidSparkle.open = open;
    return lidSparkle;
  }
  // The UV is stretched on screen 2-5x near the lash line, in a different direction per triangle, so each vertex gets
  // the screen metric J^T J (px^2 per UV^2) of its UV -> pixel map, area-weighted over its triangles. A grain round in
  // it is round on screen, and its size sets the grain's pixel floor. Stored per grain cell (px^2 per cell^2, about
  // 1-100) so it fits a mediump varying.
  const lidMetric = new Float32Array(N_MESH * 3);
  const lidMetricW = new Float32Array(N_MESH);
  function fillLidMetric(W, H, cellsPerUv) {
    lidMetric.fill(0); lidMetricW.fill(0);
    for (let t = 0; t < FACE_TRIANGLES.length; t += 3) {
      const a = FACE_TRIANGLES[t], b = FACE_TRIANGLES[t + 1], c = FACE_TRIANGLES[t + 2];
      if (a >= N_MESH || b >= N_MESH || c >= N_MESH) continue;
      const u1x = FACE_UV[2 * b] - FACE_UV[2 * a], u1y = FACE_UV[2 * b + 1] - FACE_UV[2 * a + 1];
      const u2x = FACE_UV[2 * c] - FACE_UV[2 * a], u2y = FACE_UV[2 * c + 1] - FACE_UV[2 * a + 1];
      const det = u1x * u2y - u2x * u1y;
      if (Math.abs(det) < 1e-9) continue;
      const s1x = (sx[b] - sx[a]) * W, s1y = (sy[b] - sy[a]) * H, s2x = (sx[c] - sx[a]) * W, s2y = (sy[c] - sy[a]) * H;
      // J = [s1 s2] [u1 u2]^-1
      const i00 = u2y / det, i01 = -u2x / det, i10 = -u1y / det, i11 = u1x / det;
      const j00 = s1x * i00 + s2x * i10, j01 = s1x * i01 + s2x * i11;
      const j10 = s1y * i00 + s2y * i10, j11 = s1y * i01 + s2y * i11;
      const m0 = j00 * j00 + j10 * j10, m1 = j00 * j01 + j10 * j11, m2 = j01 * j01 + j11 * j11;
      const wt = Math.abs(det);
      for (const v of [a, b, c]) {
        lidMetric[3 * v] += wt * m0; lidMetric[3 * v + 1] += wt * m1; lidMetric[3 * v + 2] += wt * m2; lidMetricW[v] += wt;
      }
    }
    for (let v = 0; v < N_MESH; v++) {
      const wt = (lidMetricW[v] || 1) * cellsPerUv * cellsPerUv;
      lidMetric[3 * v] /= wt; lidMetric[3 * v + 1] /= wt; lidMetric[3 * v + 2] /= wt;
    }
    return lidMetric;
  }
  function drawEyes(W, H, liner, mascara, shadow, browPaint) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const e of EYE_LINES) for (const i of e.upper.concat(e.lower, e.brow)) {
      x0 = Math.min(x0, sx[i] * W); x1 = Math.max(x1, sx[i] * W); y0 = Math.min(y0, sy[i] * H); y1 = Math.max(y1, sy[i] * H);
    }
    for (const i of BROWS) {
      x0 = Math.min(x0, sx[i] * W); x1 = Math.max(x1, sx[i] * W); y0 = Math.min(y0, sy[i] * H); y1 = Math.max(y1, sy[i] * H);
    }
    const pad = 0.12 * (x1 - x0);
    x0 -= pad; x1 += pad; y0 -= pad; y1 += pad;
    const srcW = x1 - x0, srcH = y1 - y0;
    if (srcW < 16 || srcH < 8) return false;
    const eyeScale = (fps === 0 || fps >= TUNING.lookSkinMinFps) ? TUNING.eyeCanvasScale : TUNING.eyeCanvasScaleLow;
    const cw = Math.min(TUNING.eyeCanvasPx, Math.ceil(srcW * eyeScale)), ch = Math.max(4, Math.ceil((cw * srcH) / srcW));
    if (eyeCanvas.width !== cw || eyeCanvas.height !== ch) { eyeCanvas.width = cw; eyeCanvas.height = ch; }
    const sideCanvas = !!(browPaint || mascara);   // 11-16: R of the brow canvas carries the lash glint, G the brow
    if (sideCanvas && (browCanvas.width !== cw || browCanvas.height !== ch)) { browCanvas.width = cw; browCanvas.height = ch; }
    const k = cw / srcW;
    const map = (q) => [(q[0] - x0) * k, (q[1] - y0) * k];
    const pathOn = (ctx, pts) => { ctx.beginPath(); pts.map(map).forEach((q, i) => (i ? ctx.lineTo(q[0], q[1]) : ctx.moveTo(q[0], q[1]))); };
    const path = (pts) => pathOn(eyeCtx, pts);
    if (sideCanvas) {
      browCtx.globalCompositeOperation = 'source-over'; browCtx.globalAlpha = 1;
      browCtx.fillStyle = '#000'; browCtx.fillRect(0, 0, cw, ch);
      browCtx.globalCompositeOperation = 'lighter';
    }
    const c = eyeCtx;
    c.globalCompositeOperation = 'source-over'; c.globalAlpha = 1;
    c.fillStyle = '#000'; c.fillRect(0, 0, cw, ch);
    c.globalCompositeOperation = 'lighter';
    const P = (i) => [sx[i] * W, sy[i] * H];
    const nowMs = performance.now();
    for (const e of EYE_LINES) {
      let up = e.upper.map(P);
      let low = e.lower.map(P);
      let outer = up[0], inner = up[up.length - 1];
      const eyeW = dist(outer, inner); // from the landmarks: the lash-line fit below never changes the eye's size
      if (eyeW < 4) continue;
      const axis = [(outer[0] - inner[0]) / eyeW, (outer[1] - inner[1]) / eyeW];
      // "Up" = perpendicular to the corner-to-corner axis, on the brow side (stable through a blink).
      const browCtr = centroid(e.brow.map(P)), mid = lerp(outer, inner, 0.5);
      let nUp = [-axis[1], axis[0]];
      if (nUp[0] * (browCtr[0] - mid[0]) + nUp[1] * (browCtr[1] - mid[1]) < 0) nUp = [-nUp[0], -nUp[1]];
      // The far eye of a turned head is foreshortened; fade both with the eye's facing.
      const fade = clamp((meshNrm[e.center * 3 + 2] - 0.15) / 0.35, 0, 1);
      if (fade <= 0) continue;
      // 11-16 (user: lashes should sit on the eye): the camera lash-line fit used to run only with a liner, so a
      // mascara-only look grew its strands from the raw MediaPipe lid points, which can float off the real lash line.
      if (liner || mascara) {
        const fit = fitLidLine(EYE_LINES.indexOf(e), e, up, low, eyeW, nUp, fade, W, H, nowMs);
        up = fit.up; low = fit.low;
        outer = up[0]; inner = up[up.length - 1];
      }
      c.globalAlpha = fade;
      if (liner) {
        const g = Object.assign({}, TUNING.liner, liner.geometry || {});
        if (g.linerStyle === 'puppy' && !(g.angle < 0)) g.angle = -8;
        if (g.linerStyle === 'tightline' && !(g.length < 0.12)) g.length = Math.min(g.length, 0.1);
        const thickOuter = g.thickness * eyeW;
        const innerShare = TUNING.linerInnerThin;
        const taper = 2;
        const floorPx = EYELINER_DARK.minPx / k; // video pixels that are one eye-canvas texel and a half
        const curve = openSpline(up, 6);
        const nC = curve.length;
        const top = [], bottom = [];
        for (let j = 0; j < nC; j++) {
          const t = 1 - j / (nC - 1); // 1 at the outer corner
          const th = Math.max(thickOuter * (innerShare + (1 - innerShare) * Math.pow(t, taper)), floorPx);
          const q = curve[j];
          // 11-16: the lower edge sits a hair inside the fitted line so no skin strip is left between liner and lash roots.
          bottom.push([q[0] - nUp[0] * eyeW * TUNING.linerRootInset * t, q[1] - nUp[1] * eyeW * TUNING.linerRootInset * t]);
          top.push([q[0] + nUp[0] * th, q[1] + nUp[1] * th]);
        }
        const ang = (g.angle * Math.PI) / 180;
        const edgeP = [P(234), P(454)].reduce((a, b) => (dist(outer, a) < dist(outer, b) ? a : b));
        const len = Math.min(g.length * eyeW, 0.8 * dist(outer, edgeP));
        const wdir = [axis[0] * Math.cos(ang) + nUp[0] * Math.sin(ang), axis[1] * Math.cos(ang) + nUp[1] * Math.sin(ang)];
        const tip = len > 0.5 ? [outer[0] + wdir[0] * len, outer[1] + wdir[1] * len] : null;
        const ring = bottom.slice().reverse();
        c.fillStyle = '#f00';
        const lookTaper = profileGain(liner, 'linerTaper', 1);
        if (tip && lookTaper > 0.001) {
          path(ring);
          const q = (base, along, above) => map([base[0] + wdir[0] * along + nUp[0] * above, base[1] + wdir[1] * along + nUp[1] * above]);
          const a = q(outer, len * 0.36, 0), b = q(tip, -len * 0.18, 0), t = map(tip);
          c.bezierCurveTo(a[0], a[1], b[0], b[1], t[0], t[1]);
          const d = q(tip, -len * 0.32, eyeW * 0.012), e2 = q(top[0], len * 0.3, 0), end = map(top[0]);
          c.bezierCurveTo(d[0], d[1], e2[0], e2[1], end[0], end[1]);
          for (let j = 1; j < top.length; j++) { const p = map(top[j]); c.lineTo(p[0], p[1]); }
        } else {
          if (tip) ring.push(tip);
          for (let j = 0; j < top.length; j++) ring.push(top[j]);
          path(ring);
        }
        c.closePath();
        c.fill();
        // Optional lower liner (linerLower): a band along the lower lid that grows from nothing at the inner
        // corner and pinches onto the shared outer corner; it fades out as the lids meet so it never stacks
        // on the upper line.
        if (g.linerLower) {
          const lidGap = dist(lerp(up[3], up[5], 0.5), lerp(low[3], low[5], 0.5)) / eyeW;
          const open = smooth01(0.06, 0.14, lidGap);
          if (open > 0.01) {
            const lcurve = openSpline(low, 6);
            const nL = lcurve.length;
            const base = clamp(g.linerLowerThickness == null ? TUNING.linerLowerThickness : g.linerLowerThickness, 0.002, 0.08) * eyeW;
            const ltop = [], lbot = [];
            for (let j = nL - 1; j >= 0; j--) { // inner → outer
              const t = 1 - j / (nL - 1);
              const th = Math.max(base * smooth01(0, 0.35, t) * (1 - smooth01(0.9, 1, t)), 0);
              const q = lcurve[j];
              ltop.push(q);
              lbot.push([q[0] - nUp[0] * th, q[1] - nUp[1] * th]);
            }
            ltop.push(outer); lbot.push(outer);
            c.globalAlpha = fade * open;
            path(ltop.concat(lbot.reverse()));
            c.closePath();
            c.fill();
            c.globalAlpha = fade;
          }
        }
      }
      if (browPaint) {
        // Landmarks stay put. Fill slides a fixed distance toward the lid. No per-frame camera read.
        // Drawn on a side canvas so G stays mascara and A carries the brow (looks can wear both).
        const lower0 = e.brow.map(P);
        const upper0 = EYES[EYE_LINES.indexOf(e)].brow.slice().reverse().map(P);
        const lowC = centroid(lower0), upC = centroid(upper0);
        const browH = Math.abs((upC[0] - lowC[0]) * nUp[0] + (upC[1] - lowC[1]) * nUp[1]) || eyeW * 0.08;
        const towardEye = (q, dist) => [q[0] - nUp[0] * dist, q[1] - nUp[1] * dist];
        const drop = EYEBROW_PRESET.dropTowardEye * browH;
        const upper = upper0.map((q) => towardEye(q, drop));
        const lower = lower0.map((q) => {
          const nq = towardEye(q, drop);
          const past = (nq[0] - q[0]) * (-nUp[0]) + (nq[1] - q[1]) * (-nUp[1]);
          return past > 0 ? q : nq;
        });
        const head = lower[lower.length - 1], tail = lower[0], arch = lower[Math.floor(lower.length / 2)];
        const h = map(head), t = map(tail);
        const vx = tail[0] - head[0], vy = tail[1] - head[1];
        const d2 = vx * vx + vy * vy || 1;
        const archT = clamp01(((arch[0] - head[0]) * vx + (arch[1] - head[1]) * vy) / d2);
        const gB = browCtx.createLinearGradient(h[0], h[1], t[0], t[1]);
        const gStop = (d) => 'rgb(0,' + Math.round(clamp01(d) * 255) + ',0)';
        gB.addColorStop(0, gStop(EYEBROW_PRESET.headDensity));
        gB.addColorStop(archT, gStop(EYEBROW_PRESET.archDensity));
        gB.addColorStop(1, gStop(EYEBROW_PRESET.tailDensity));
        browCtx.globalAlpha = fade;
        browCtx.fillStyle = gB;
        pathOn(browCtx, lower.concat(upper));
        browCtx.closePath();
        browCtx.fill();
        // 11-16 v2 (render: the upper hairs of the brow kept their black): the hair tint uses the person's own brow ring, not the
        // shape dropped toward the eye, widened by a fifth of the brow height so the top and head hairs are inside. B channel.
        browCtx.fillStyle = '#0000ff'; browCtx.strokeStyle = '#0000ff';
        browCtx.lineJoin = 'round'; browCtx.lineWidth = Math.max(1, EYEBROW_PRESET.ringWiden * browH * k);
        pathOn(browCtx, lower0.concat(upper0)); browCtx.closePath(); browCtx.fill(); browCtx.stroke();
      }
      const ip = shadow && shadow.geometry && shadow.geometry.innerPoint;
      if (ip) {
        // White pearl at the inner corner: nose side and a little below it, as round as the eye is wide.
        const ctr = map([inner[0] - axis[0] * 0.05 * eyeW - nUp[0] * 0.12 * eyeW, inner[1] - axis[1] * 0.05 * eyeW - nUp[1] * 0.12 * eyeW]);
        const rr = clamp(ip.radius, 0.05, 0.4) * eyeW * k;
        const g2 = c.createRadialGradient(ctr[0], ctr[1], 0, ctr[0], ctr[1], rr);
        g2.addColorStop(0, 'rgba(0,0,255,1)');
        g2.addColorStop(0.5, 'rgba(0,0,255,0.7)');
        g2.addColorStop(1, 'rgba(0,0,255,0)');
        c.fillStyle = g2;
        c.beginPath(); c.arc(ctr[0], ctr[1], rr, 0, Math.PI * 2); c.fill();
      }
      const lookPearl = profileGain(shadow, 'underEyePearl', 1);
      if (lookPearl > 0.001 && ip) {
        // Narrow feathered band follows the lower lash line; no red secondary shadow or fixed screen ellipse.
        const curve = openSpline(low.slice().reverse(), 6);
        c.lineCap = 'round'; c.lineJoin = 'round'; c.strokeStyle = '#00f';
        for (let pass = 0; pass < 3; pass++) {
          c.lineWidth = eyeW * k * (0.055 - pass * 0.014);
          for (let j = 1; j < curve.length; j++) {
            const t = j / (curve.length - 1);
            const feather = smooth01(0.08, 0.28, t) * (1 - smooth01(0.7, 0.94, t));
            c.globalAlpha = fade * lookPearl * feather * (0.13 + pass * 0.09);
            const p0 = map([curve[j-1][0] - nUp[0]*eyeW*0.045, curve[j-1][1] - nUp[1]*eyeW*0.045]);
            const p1 = map([curve[j][0] - nUp[0]*eyeW*0.045, curve[j][1] - nUp[1]*eyeW*0.045]);
            c.beginPath(); c.moveTo(p0[0],p0[1]); c.lineTo(p1[0],p1[1]); c.stroke();
          }
        }
        c.globalAlpha = fade;
      }
      if (mascara) {
        const mg = Object.assign({ length: 1, thickness: 1 }, mascara.geometry || {});
        const lengthen = (0.75 + 0.5 * clamp01(mascara.intensity)) * clamp(mg.length, 0.5, 2.5);
        // 11-09: a look can carry its own lash shape, read from the look video's close-ups (research/lash_ref/looks.json).
        // Every field is optional; unset keeps the global TUNING default, so older looks draw as before.
        const nLash = mg.lashCount ? clamp(Math.round(mg.lashCount), 6, 40) : clamp(Math.round(TUNING.lashCount * mg.thickness), 8, 24);
        const lashSweepK = mg.lashSweep != null ? clamp(mg.lashSweep, 0, 1.2) : TUNING.lashSweep;   // 0 = straight (a comb)
        const lashClumpK = mg.lashClump != null ? clamp(mg.lashClump, 0, 0.5) : TUNING.lashClump;   // tip pull toward the 3-strand group
        const lashFanDeg = mg.lashFan != null ? clamp(mg.lashFan, 0, 90) : 62;                        // spread over the lid, degrees (0 = parallel)
        const lashJitterK = mg.lashJitter != null ? clamp(mg.lashJitter, 0, 1.5) : 1;                 // 0 = evenly spaced, same length
        const lowerLenK = mg.lowerLen != null ? clamp(mg.lowerLen, 0, 4) : 1;                         // lower lash length multiple
        const lowerAlphaK = mg.lowerAlpha != null ? clamp(mg.lowerAlpha, 0, 4) : 1;                   // lower lash opacity multiple
        const lashWidthK = mg.lashWidth != null ? clamp(mg.lashWidth, 0.4, 2) : 1;                   // strand root width multiple
        const bunchLenK = mg.falseLashLen != null ? clamp(mg.falseLashLen, 0.5, 2) : 1;              // attached bunch length multiple
        c.strokeStyle = '#0f0'; c.lineCap = 'round'; c.lineJoin = 'round';
        // 11-08 video: the far eye of a turned head kept its liner but lost its lashes (both used one fade over 0.35 of facing).
        // Lashes stand off the lid, so they stay readable at a steeper angle than the liner: their own, shorter fade span.
        const lashFade = clamp((meshNrm[e.center * 3 + 2] - 0.15) / TUNING.lashFadeSpan, 0, 1);
        c.globalAlpha = lashFade;
        // Open eye: lashes rise from the margin and curl up. Closed: they hang down over the lid.
        const gap = dist(lerp(up[3], up[5], 0.5), lerp(low[3], low[5], 0.5)) / eyeW;
        // 11-08: the lid gap alone cannot tell a squint from a blink; the blendshape can. The smaller of the two wins.
        const openness = Math.min(clamp((gap - 0.06) / 0.18, 0, 1), blinkOpenness(EYE_LINES.indexOf(e)));
        // 12-01 (user: lashes should also look right on a slightly closed eye): below openness 0.6 the upper lashes used to
        // flip straight down, so a narrow or squinting eye (lid gap under ~0.17 eye widths) showed hanging lashes. A closing
        // lid turns them toward the camera first: they stay up and foreshorten until lashCloseTurn[1], pass the camera
        // (shortest, lashCloseMinLen) and hang down only below lashCloseTurn[0]. An open eye (>= [1]) is unchanged.
        const [turnLo, turnHi] = TUNING.lashCloseTurn;
        const turnC = 2 * smooth01(turnLo, turnHi, openness) - 1;
        const lu = turnC >= 0 ? nUp : [-nUp[0], -nUp[1]];
        const closeLenK = Math.max(TUNING.lashCloseMinLen, Math.abs(turnC));
        // ── Lash generator v2 (11-16, after several parameter-only rounds failed). Three structural changes, not value tweaks:
        //  1) two-stage strand: a short, thick, dark ROOT stage that leaves the lid almost head-on (seen from the front a curled
        //     lash's base is foreshortened into a dense dark line on the lid), then the CURL stage that turns up and out and
        //     tapers to nothing. Root direction and tip direction differ, so the strand sits on the lid and curls.
        //  2) volume = micro clusters: 1-3 strands per anchor (look thickness), small root / angle / length differences, tips
        //     pulled toward the cluster by lashClump. The strand width is not raised.
        //  3) darkness: the shader gives a strand's core its own coverage (uLashCore), so a lash is no longer capped at ~60 %
        //     grey by the look's coverage (that cap is why width / length changes never showed on the phone).
        // Every random value is fixed by the strand index (seeded), nothing is regenerated per frame.
        const lookCurl = profileGain(mascara, 'lashCurl', 1);
        const LASH_SEG = 9;
        const lashSpacePx = (eyeW * k * 0.95) / Math.max(1, nLash - 1);
        const lashRootPx = Math.max(0.9, eyeW * TUNING.lashWidth * lashWidthK * k, TUNING.lashMinPx * k);
        const widthShrink = clamp(lashSpacePx / (2.2 * lashRootPx), 0.85, 1);
        eyeDbg.lashShrink = widthShrink;
        const unit = (d) => { const n = Math.hypot(d[0], d[1]) || 1; return [d[0] / n, d[1] / n]; };
        const rot = (d, th) => [d[0] * Math.cos(th) + axis[0] * Math.sin(th), d[1] * Math.cos(th) + axis[1] * Math.sin(th)];
        // root, root direction, tip direction, length, root width (video px), darkness 0..1, glint 0..1, keep width (no shrink)
        const lash = (root, rootDir, tipDir, L, w, dark, glint, keepW, rootStage) => {
          const rs = rootStage == null ? TUNING.lashRootStage : rootStage;
          const P1 = [root[0] + rootDir[0] * rs * L, root[1] + rootDir[1] * rs * L];
          const C = [P1[0] + rootDir[0] * 0.3 * L, P1[1] + rootDir[1] * 0.3 * L];
          const P3 = [P1[0] + tipDir[0] * (1 - rs) * L, P1[1] + tipDir[1] * (1 - rs) * L];
          const at = (t) => {
            if (t <= rs) return lerp(root, P1, t / rs);
            const q = (t - rs) / (1 - rs), a2 = 1 - q;
            return [a2 * a2 * P1[0] + 2 * a2 * q * C[0] + q * q * P3[0], a2 * a2 * P1[1] + 2 * a2 * q * C[1] + q * q * P3[1]];
          };
          const wPx = Math.max(w * k, TUNING.lashMinPx * Math.min(1, w / (eyeW * TUNING.lashWidth)) * k) * (keepW ? 1 : widthShrink);
          const halfW = (t) => 0.5 * Math.max(0.9, wPx) * (t <= rs ? 1 : Math.pow(Math.max(0, 1 - Math.pow((t - rs) / (1 - rs), 1.6)), 0.8));
          const pts = [];
          for (let s2 = 0; s2 <= LASH_SEG; s2++) pts.push(map(at(s2 / LASH_SEG)));
          for (let s2 = 0; s2 < LASH_SEG; s2++) {
            const t0 = s2 / LASH_SEG, t1 = (s2 + 1) / LASH_SEG;
            const a0 = pts[s2], a1 = pts[s2 + 1];
            const nn = unit([-(a1[1] - a0[1]), a1[0] - a0[0]]);
            const h0 = halfW(t0), h1 = halfW(t1);
            const tm = clamp01(((t0 + t1) * 0.5 - TUNING.lashRootHold) / (1 - TUNING.lashRootHold));
            c.fillStyle = 'rgb(0,' + Math.round(255 * clamp01(dark) * (1 - TUNING.lashTipFade * tm)) + ',0)';
            c.beginPath();
            c.moveTo(a0[0] + nn[0] * h0, a0[1] + nn[1] * h0); c.lineTo(a1[0] + nn[0] * h1, a1[1] + nn[1] * h1);
            c.lineTo(a1[0] - nn[0] * h1, a1[1] - nn[1] * h1); c.lineTo(a0[0] - nn[0] * h0, a0[1] - nn[1] * h0);
            c.closePath(); c.fill();
          }
          // Glint: a thin light line along the upper edge of the curl bend, on the R of the brow canvas (shader adds room light).
          if (glint > 0 && TUNING.lashGloss > 0) {
            browCtx.lineCap = 'round'; browCtx.lineWidth = Math.max(0.5, 0.35 * lashRootPx);
            browCtx.strokeStyle = 'rgb(' + Math.round(255 * clamp01(glint)) + ',0,0)';
            browCtx.globalAlpha = clamp01(c.globalAlpha);
            browCtx.beginPath();
            for (let s3 = 0; s3 <= 5; s3++) {
              const tg = rs + (0.45 * s3) / 5, a3 = map(at(tg)), b3 = map(at(Math.min(1, tg + 0.05)));
              let gn = unit([-(b3[1] - a3[1]), b3[0] - a3[0]]);
              if (gn[0] * nUp[0] + gn[1] * nUp[1] < 0) gn = [-gn[0], -gn[1]];
              const gx = a3[0] + gn[0] * 0.8, gy = a3[1] + gn[1] * 0.8;
              if (s3) browCtx.lineTo(gx, gy); else browCtx.moveTo(gx, gy);
            }
            browCtx.stroke();
          }
        };
        // Strand roots sit at a fixed share (u) of the lid curve's ARC LENGTH (11-08), on the same curve the liner follows.
        const arcAt = (pts) => {
          const curve = openSpline(pts, 6), cum = [0];
          for (let i = 1; i < curve.length; i++) cum.push(cum[i - 1] + dist(curve[i - 1], curve[i]));
          const total = cum[cum.length - 1] || 1;
          return (u) => {
            const want = clamp(u, 0, 1) * total;
            let j = 1;
            while (j < cum.length - 1 && cum[j] < want) j++;
            const span = cum[j] - cum[j - 1] || 1;
            return lerp(curve[j - 1], curve[j], clamp((want - cum[j - 1]) / span, 0, 1));
          };
        };
        // 2.5D for a turned head (11-08): the eye loses width as it faces away, the lashes' height does not.
        const facing = clamp(meshNrm[e.center * 3 + 2], 0, 1);
        const turn = clamp((TUNING.lashTurnFrom - facing) / 0.4, 0, 1);
        const upStretch = 1 + turn * (1 / clamp(facing, TUNING.lashFacingMin, 1) - 1);
        const nxy = Math.hypot(meshNrm[e.center * 3], meshNrm[e.center * 3 + 1]) || 1;
        const leanDir = [(-meshNrm[e.center * 3] / nxy) * TUNING.lashYawLean * turn, (-meshNrm[e.center * 3 + 1] / nxy) * TUNING.lashYawLean * turn];
        const sweep = (u) => lashSweepK * (0.25 + clamp01(u));
        const bend = (curl, u, k2) => [curl[0] + axis[0] * sweep(u) * k2, curl[1] + axis[1] * sweep(u) * k2];
        const lean = (d) => {
          const ax = d[0] * axis[0] + d[1] * axis[1];
          const along = [axis[0] * ax, axis[1] * ax], across = [d[0] - along[0], d[1] - along[1]];
          return [along[0] + across[0] * upStretch + leanDir[0], along[1] + across[1] * upStretch + leanDir[1]];
        };
        const arcUp = arcAt(up.slice().reverse()), arcLow = arcAt(low.slice().reverse());
        // Upper root inset at u (0 inner .. 1 outer), video px: the zone value eased inner → middle → outer, capped by
        // lashRootInsetMax and by a share of the lid gap at that point (measured along nUp, 0 for a closed eye).
        const rootInsetAt = (u) => {
          const z = TUNING.lashRootInsetZone;
          const base = u < 0.5 ? z[0] + (z[1] - z[0]) * smooth01(0, 0.5, u) : z[1] + (z[2] - z[1]) * smooth01(0.5, 1, u);
          const a = arcUp(u), b = arcLow(u);
          const gapW = Math.max(0, (a[0] - b[0]) * nUp[0] + (a[1] - b[1]) * nUp[1]) / eyeW;
          return eyeW * Math.min(base, TUNING.lashRootInsetMax, TUNING.lashRootInsetGap * gapW);
        };
        // Zones (inner 0..0.25, middle, outer 0.75..1): extra outward curl of the tip, degrees.
        const zoneCurl = (u) => (u < 0.25 ? TUNING.lashZoneCurl[0] : u < 0.75 ? TUNING.lashZoneCurl[1] : TUNING.lashZoneCurl[2]) * Math.PI / 180;
        const curlK = 0.5 + 0.5 * lookCurl;
        // Micro-cluster size from the look density, capped by the total (render 11-16: 22 anchors x 3 = 66 strands fused into a black block).
        const perAnchor = clamp(Math.round((TUNING.lashTotal * clamp(mg.thickness, 0.4, 1.5)) / nLash), 1, 3);
        eyeDbg.lashStrands = nLash * perAnchor;
        for (let i = 0; i < nLash; i++) {
          const u = clamp(0.06 + (0.94 * (i + 0.6 * lashJitterK * (seeded(i + 300) - 0.5))) / (nLash - 1), 0.04, 1);
          const th = ((u - 0.4) * lashFanDeg * Math.PI) / 180 + (seeded(i) - 0.5) * 0.22 * lashJitterK;
          // Root stage: up the lid at half the fan angle (the base of a lash leaves the lid nearly straight).
          const rootDir = unit(lean(rot(lu, th * 0.5)));
          // Curl stage: the full fan plus the zone's outward curl and the look's sweep toward the outer corner.
          const tipDir = unit(lean(bend(rot(lu, th + zoneCurl(u) * curlK), u, 0.6 * curlK)));
          const prof0 = 0.45 + 0.55 * smooth01(0, 0.7, Math.min(1, u)) + (u > 0.75 ? 0.08 : 0);
          const prof = 1 - (1 - prof0) * clamp01(lashJitterK);
          const wisp = seeded(i + 500) > 0.8 ? 1.15 : 1;
          const L = eyeW * TUNING.lashLength * lengthen * closeLenK * prof * (1 + (0.78 + 0.34 * seeded(i + 100) - 1) * lashJitterK) * (lashJitterK < 0.5 ? 1 : wisp);
          const r0 = arcUp(u), rIn = rootInsetAt(u);
          const root = [r0[0] - nUp[0] * rIn, r0[1] - nUp[1] * rIn];
          const w = eyeW * TUNING.lashWidth * lashWidthK;
          const ownTip = [root[0] + tipDir[0] * L, root[1] + tipDir[1] * L];
          for (let m = 0; m < perAnchor; m++) {
            if (m === 0) { lash(root, rootDir, tipDir, L, w, 0.75 + 0.2 * seeded(i + 700), 0.35 + 0.5 * seeded(i + 800), false); continue; }
            // Cluster mates: root a little to either side along the lid, a few degrees apart, shorter, tip pulled to the main tip.
            const sgn = m === 1 ? -1 : 1, off = sgn * eyeW * 0.012 * (0.6 + 0.4 * seeded(i * 7 + m));
            const rm = [root[0] + axis[0] * off, root[1] + axis[1] * off];
            const Lm = L * (0.78 + 0.14 * seeded(i * 11 + m));
            let td = unit(rot(tipDir, sgn * 0.1 * (0.5 + seeded(i * 13 + m))));
            const tipM = [rm[0] + td[0] * Lm, rm[1] + td[1] * Lm];
            const pullK = clamp01(lashClumpK * clamp01(mascara.intensity) * 2);
            td = unit([tipM[0] + (ownTip[0] - tipM[0]) * pullK - rm[0], tipM[1] + (ownTip[1] - tipM[1]) * pullK - rm[1]]);
            lash(rm, rootDir, td, Lm, w * 0.8, 0.6 + 0.2 * seeded(i * 17 + m), 0, false);
          }
        }
        // Lower lashes (11-16 v2): their own settings (TUNING.lower), apart from the upper ones, and visible on a phone (they were
        // ~3 px long at ~20 % darkness). Longer and darker toward the outer corner.
        const LW = TUNING.lower;
        c.globalAlpha = clamp01(lashFade * Math.min(1, LW.alpha * lowerAlphaK) * openness);
        const nLow = mg.lower === false ? 0 : mg.lowerCount != null ? clamp(Math.round(mg.lowerCount), 0, 12) : Math.min(8, Math.round(nLash / 3));
        for (let i = 0; i < nLow && openness > 0; i++) {
          const u = 0.3 + (0.65 * (i + 0.5 * (seeded(i + 400) - 0.5))) / Math.max(1, nLow - 1);
          const th = ((u - 0.4) * 40 * Math.PI) / 180;
          const down = [-nUp[0], -nUp[1]];
          const rootDir = unit(lean(rot(down, th * 0.5)));
          const tipDir = unit(lean(bend(rot(down, th), u, 0.3)));
          const L = eyeW * TUNING.lashLength * LW.length * lowerLenK * lengthen * (0.75 + 0.5 * u) * (0.85 + 0.3 * seeded(i + 200));
          const rl = arcLow(u), insL = eyeW * LW.inset;
          lash([rl[0] + nUp[0] * insL, rl[1] + nUp[1] * insL], rootDir, tipDir, L, LW.width * eyeW * TUNING.lashWidth * lashWidthK, 0.7 + 0.3 * u, 0, true, LW.rootStage);
        }
        c.globalAlpha = lashFade;
        // The attached bunches below keep their own geometry from the look video; they draw with the same two-stage strand.
        const strand = (root, dir, curl, L, w) => lash(root, dir, unit([dir[0] + curl[0] * 0.6, dir[1] + curl[1] * 0.6]), L, w, 1, 0, false);
        // Attached lashes from the look video: bunches of strands, tips gathered by converge (A-shape).
        if (Array.isArray(mg.falseLash)) {
          for (const cl of mg.falseLash) {
            const isLower = cl.edge === 'lower';
            if (isLower && openness <= 0) continue;
            c.globalAlpha = isLower ? lashFade * 0.85 * openness : lashFade;
            const arcEdge = isLower ? arcLow : arcUp;
            const n = clamp(Math.round(cl.strands), 1, 8);
            for (let j = 0; j < n; j++) {
              const t = n > 1 ? j / (n - 1) - 0.5 : 0;
              const uu = clamp(cl.u + t * cl.spread, 0.04, 1);
              const thBase = isLower ? ((uu - 0.4) * 40 * Math.PI) / 180 : ((uu - 0.35) * 50 * Math.PI) / 180;
              const th = thBase + t * (0.25 - 0.55 * clamp01(cl.converge));
              const base = isLower ? [-nUp[0], -nUp[1]] : lu;
              const dir = lean([base[0] * Math.cos(th) + axis[0] * Math.sin(th), base[1] * Math.cos(th) + axis[1] * Math.sin(th)]);
              const L = eyeW * TUNING.falseLashMm * bunchLenK * (isLower ? 1 : closeLenK) * clamp(cl.mm, 3, 16) * (0.94 + 0.12 * seeded(j + 600 + Math.round(cl.u * 100)));
              const curl = bend([base[0] * clamp(cl.lift, 0, 1.5), base[1] * clamp(cl.lift, 0, 1.5)], uu, isLower ? 0.5 : 1);
              const rt = arcEdge(uu), ins = isLower ? -0.7 * eyeW * TUNING.lashRootInset : rootInsetAt(uu);
              strand([rt[0] - nUp[0] * ins, rt[1] - nUp[1] * ins], dir, curl, L, eyeW * TUNING.lashWidth * TUNING.falseLashWidth * lashWidthK * (isLower ? 0.7 : 1), [0, 0]);
            }
          }
        }
        // Lash line: the coated roots darken and thicken the upper lid margin (the most visible
        // mascara change at selfie distance).
        c.globalAlpha = lashFade * TUNING.lashLineAlpha;
        c.strokeStyle = '#0f0';
        c.lineWidth = Math.max(0.6, TUNING.lashLineWidth * eyeW * k);
        path(up.slice(0, -1)); c.stroke();
        // 11-16: a soft shade line along the fitted lower lid line, so the lower lashes grow out of a dense edge. It fades
        // as the eye closes and is paler at the inner third.
        if (openness > 0 && TUNING.lowerLineAlpha > 0) {
          const lc = openSpline(low.slice().reverse(), 6);
          c.lineCap = 'round'; c.lineWidth = Math.max(0.6, 0.010 * eyeW * k);
          for (let j = 1; j < lc.length; j++) {
            const tj = j / (lc.length - 1);
            c.globalAlpha = clamp01(lashFade * TUNING.lowerLineAlpha * openness * (0.4 + 0.6 * smooth01(0, 0.3, tj)));
            const a0 = map([lc[j - 1][0] + nUp[0] * eyeW * 0.004, lc[j - 1][1] + nUp[1] * eyeW * 0.004]);
            const a1 = map([lc[j][0] + nUp[0] * eyeW * 0.004, lc[j][1] + nUp[1] * eyeW * 0.004]);
            c.beginPath(); c.moveTo(a0[0], a0[1]); c.lineTo(a1[0], a1[1]); c.stroke();
          }
        }
        c.globalAlpha = fade;
      }
    }
    c.globalAlpha = 1; c.globalCompositeOperation = 'source-over';
    // The brow stays on its own canvas (green) and goes up as its own texture (uBrowTex). 11-06 /ar-debug: it used to be
    // packed into this canvas's alpha with putImageData. A 2D canvas stores premultiplied colour, so every texel outside
    // the brow (alpha 0) lost its liner (r) and mascara (g) on the phone WebView: no liner or lashes in any look with a
    // brow, while desktop Chrome kept the colour (the headless repro showed them). This canvas now stays opaque.
    eyeRect[0] = x0 / W; eyeRect[1] = y0 / H; eyeRect[2] = srcW / W; eyeRect[3] = srcH / H;
    return true;
  }
  // ── Blush from the face points: the cheek ellipse in the face's UV space (soft peach coral look) ──
  // Same cheek landmarks as the baked mask; placement moves the centre (apple = cheekbone, under_eye = toward the
  // lower lid, side = toward the ear), size scales the radii, the rotation follows the line from the inner to the
  // outer cheek point. Clipped to below the lower lid. The mesh carries it with the face, so it turns with the head.
  const UVP = (i) => [FACE_UV[2 * i], FACE_UV[2 * i + 1]];
  const LOWER_LID_MID = [145, 374];
  function blushShape(placement, size) {
    const faceW = dist(UVP(FACE_EDGES[0]), UVP(FACE_EDGES[1]));
    return CHEEKS.map((cheek, k) => {
      const inner = UVP(cheek.inner), outer = UVP(cheek.outer), lid = UVP(LOWER_LID_MID[k]);
      // Apple: under the pupil, half way from the lower lid to the lower cheek point and a little outward (the
      // baked default sits lower and outside the eye's column, on the side of the cheek).
      const low = UVP(cheek.low);
      let ctr = [lid[0] + (low[0] - lid[0]) * 0.5 + (outer[0] - inner[0]) * 0.15, lid[1] + (low[1] - lid[1]) * 0.5 + (outer[1] - inner[1]) * 0.15];
      if (placement === 'under_eye') ctr = lerp(ctr, lid, 0.5);
      else if (placement === 'side') ctr = lerp(ctr, outer, 0.45);
      const ang = Math.atan2(outer[1] - inner[1], outer[0] - inner[0]);
      return {
        e: [ctr[0], ctr[1], faceW * TUNING.blushSize[0] * TUNING.appleScale * size, faceW * TUNING.blushSize[1] * TUNING.appleScale * size],
        r: [Math.cos(ang), Math.sin(ang), lid[1]],
      };
    });
  }
  // Nose-tip flush (video look noseFlush): an ellipse between the nose tip points 4 and 1, as wide as the nostril wings
  // (48–278) apart. UV space, so it moves with the face like the cheek ellipses.
  function noseFlushShape() {
    const ctr = lerp(UVP(4), UVP(1), 0.5);
    const noseW = dist(UVP(48), UVP(278));
    return [ctr[0], ctr[1], noseW * 0.5, noseW * 0.38];
  }
  const mouthN = [0, 0, 1];
  function updateMesh(W, H) {
    for (let i = 0; i < N_MESH; i++) {
      // Clip space of the mirrored display; MediaPipe z: smaller = closer, so depth LESS keeps the near surface.
      meshPos[i * 3] = 1 - 2 * sx[i];
      meshPos[i * 3 + 1] = 1 - 2 * sy[i];
      meshPos[i * 3 + 2] = clamp(sz[i], -0.99, 0.99);
      // Shading frame: x right on the (mirrored) screen, y up, z toward the viewer, in pixels.
      scr[i * 3] = -sx[i] * W;
      scr[i * 3 + 1] = -sy[i] * H;
      scr[i * 3 + 2] = -sz[i] * W;
    }
    meshNrm.fill(0);
    for (let t = 0; t < FACE_TRIANGLES.length; t += 3) {
      const a = FACE_TRIANGLES[t] * 3, b = FACE_TRIANGLES[t + 1] * 3, c = FACE_TRIANGLES[t + 2] * 3;
      const ux = scr[b] - scr[a], uy = scr[b + 1] - scr[a + 1], uz = scr[b + 2] - scr[a + 2];
      const vx = scr[c] - scr[a], vy = scr[c + 1] - scr[a + 1], vz = scr[c + 2] - scr[a + 2];
      const nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      for (const k of [a, b, c]) { meshNrm[k] += nx; meshNrm[k + 1] += ny; meshNrm[k + 2] += nz; }
    }
    let zSum = 0;
    for (let i = 0; i < N_MESH; i++) zSum += meshNrm[i * 3 + 2];
    const sign = zSum < 0 ? -1 : 1;
    for (let i = 0; i < N_MESH; i++) {
      const k = i * 3;
      const len = Math.hypot(meshNrm[k], meshNrm[k + 1], meshNrm[k + 2]) || 1;
      meshNrm[k] = (sign * meshNrm[k]) / len;
      meshNrm[k + 1] = (sign * meshNrm[k + 1]) / len;
      meshNrm[k + 2] = (sign * meshNrm[k + 2]) / len;
    }
    // Mouth orientation: mean normal of the lip rings (upper lip faces down, lower up; the mean is the mouth).
    let mx = 0, my = 0, mz = 0;
    for (const i of LIPS_OUTER.concat(LIPS_INNER)) { mx += meshNrm[i * 3]; my += meshNrm[i * 3 + 1]; mz += meshNrm[i * 3 + 2]; }
    const ml = Math.hypot(mx, my, mz) || 1;
    mouthN[0] = mx / ml; mouthN[1] = my / ml; mouthN[2] = mz / ml;
    // Forehead cap: each upper-oval point and one pushed up along the face's chin → forehead axis (pixels, so aspect is kept).
    let ux = (sx[10] - sx[152]) * W, uy = (sy[10] - sy[152]) * H;
    const ul = Math.hypot(ux, uy) || 1; ux /= ul; uy /= ul;
    const fh = Math.hypot((sx[10] - sx[9]) * W, (sy[10] - sy[9]) * H) * TUNING.foundCapLen;
    for (let i = 0; i < NC; i++) {
      const v = FOREHEAD_CAP[i], e = fh * CAP_W[i];
      const qx = sx[v] + (ux * e) / W, qy = sy[v] + (uy * e) / H;
      for (let r = 0; r < 2; r++) {
        const k = (2 * i + r) * 3;
        capPos[k] = 1 - 2 * (r ? qx : sx[v]);
        capPos[k + 1] = 1 - 2 * (r ? qy : sy[v]);
        capPos[k + 2] = clamp(sz[v], -0.99, 0.99);
        capNrm[k] = meshNrm[v * 3]; capNrm[k + 1] = meshNrm[v * 3 + 1]; capNrm[k + 2] = meshNrm[v * 3 + 2];
      }
    }
    // Jawline skirt: each outline point and one pushed out along the outline's normal (pixels, away from the nose tip).
    // aUv = (0 at the outline → 1 outside, ribbon weight × this side's turn fade, the same fade the mesh paint gets).
    const skirt = Math.hypot((sx[234] - sx[454]) * W, (sy[234] - sy[454]) * H) * TUNING.jawSkirt;
    const yaw = (sz[234] - sz[454]) / Math.max(1e-4, Math.abs(sx[234] - sx[454]));
    for (let side = 0; side < 2; side++) {
      const ids = JAW_SKIRT[side], vis = 1 - smooth01(0.08, 0.25, side ? -yaw : yaw);
      for (let i = 0; i < NSK; i++) {
        const v = ids[i], p = ids[Math.max(0, i - 1)], q = ids[Math.min(NSK - 1, i + 1)];
        let nx = (sy[q] - sy[p]) * H, ny = -(sx[q] - sx[p]) * W;
        const nl = Math.hypot(nx, ny) || 1; nx /= nl; ny /= nl;
        if (nx * (sx[v] - sx[4]) * W + ny * (sy[v] - sy[4]) * H < 0) { nx = -nx; ny = -ny; }
        const ox = sx[v] + (nx * skirt) / W, oy = sy[v] + (ny * skirt) / H;
        for (let r = 0; r < 2; r++) {
          const k = (side * NSK + i) * 2 + r;
          jawPos[k * 3] = 1 - 2 * (r ? ox : sx[v]);
          jawPos[k * 3 + 1] = 1 - 2 * (r ? oy : sy[v]);
          jawPos[k * 3 + 2] = clamp(sz[v], -0.99, 0.99);
          jawNrm[k * 3] = meshNrm[v * 3]; jawNrm[k * 3 + 1] = meshNrm[v * 3 + 1]; jawNrm[k * 3 + 2] = meshNrm[v * 3 + 2];
          jawUv[k * 2] = r; jawUv[k * 2 + 1] = JAW_SKIRT_W[i] * vis;
        }
      }
    }
  }

  // ── Scene / light estimation every 0.5 s (AR_SPEC 6-6-1) ─────────────
  const grainCanvas = document.createElement('canvas');
  grainCanvas.width = 24; grainCanvas.height = 24;
  const grainCtx = grainCanvas.getContext('2d', { willReadFrequently: true });
  // Camera grain: std of the 3×3 high-pass of linear luminance on a cheek patch, relative to its mean.
  // Camera blur: how far that noise spreads, from the lag-1 correlation of the residual from a 5×5 mean
  // (≈ 0 for sharp per-pixel noise, about (w - 1) / w for noise smeared over w px by focus or compression).
  function measureCamera(W, H) {
    const cheek = meshNrm[50 * 3 + 2] >= meshNrm[280 * 3 + 2] ? 50 : 280;
    const N = 24;
    const x0 = clamp(Math.round(sx[cheek] * W) - N / 2, 0, W - N), y0 = clamp(Math.round(sy[cheek] * H) - N / 2, 0, H - N);
    grainCtx.drawImage(frameSrc || video, x0, y0, N, N, 0, 0, N, N);
    const d = grainCtx.getImageData(0, 0, N, N).data;
    const L = new Float32Array(N * N);
    for (let i = 0; i < N * N; i++) L[i] = lumOf(toLin(d[i * 4] / 255), toLin(d[i * 4 + 1] / 255), toLin(d[i * 4 + 2] / 255));
    let sum = 0, sq = 0, mean = 0, n = 0;
    for (let y = 1; y < N - 1; y++) {
      for (let x = 1; x < N - 1; x++) {
        let m = 0;
        for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) m += L[(y + dy) * N + x + dx];
        const hp = L[y * N + x] - m / 9;
        sum += hp; sq += hp * hp; mean += L[y * N + x]; n++;
      }
    }
    const sd = Math.sqrt(Math.max(0, sq / n - (sum / n) * (sum / n)));
    const R = new Float32Array(N * N);
    for (let y = 2; y < N - 2; y++) {
      for (let x = 2; x < N - 2; x++) {
        let m = 0;
        for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) m += L[(y + dy) * N + x + dx];
        R[y * N + x] = L[y * N + x] - m / 25;
      }
    }
    let rr = 0, rl = 0;
    for (let y = 2; y < N - 3; y++) {
      for (let x = 2; x < N - 3; x++) {
        const r = R[y * N + x];
        rr += r * r;
        rl += r * (R[y * N + x + 1] + R[(y + 1) * N + x]) / 2;
      }
    }
    const rho = rr > 1e-12 ? clamp(rl / rr, 0, 0.95) : 0;
    return {
      grain: clamp(sd / Math.max(1e-3, mean / n), 0, TUNING.grainMax),
      blur: clamp(1 / (1 - rho), 1, TUNING.blurMax),
    };
  }
  const stats = document.createElement('canvas');
  const statsCtx = stats.getContext('2d', { willReadFrequently: true });
  const light = {
    color: [1, 1, 1], colorConf: 0, dir: [0, 0.3, 0.95], strength: 1, dirConf: 0, matchR2: -1,
    lipMeanLum: 0.12, skinMeanLum: TUNING.skinRefLum, bgFraction: 0, samples: 0,
    lipRed: 0.2, skinRed: 0.2, grain: 0, blur: 1, lipColor: [0.12, 0.06, 0.06], lipUpLow: 1,
    skinColor: [0.42, 0.28, 0.22], colorSamples: 0, colorDelta: 1,
    snapColor: false, refSkinLab: null, blownFrac: 0, fitR2: 0, fitRel: 0,
    sh: [1, 0, 0, 0, 0, 0, 0, 0, 0], shDirectional: 0.5, shCond: 0, shUsed: false, colorEdgeW: 0,
    trusted: null, trustedLostAt: 0,   // 6-1a: last trusted light colour (TUNING.lightTrustHold)
    rawRb: 1, rawGm: 1,   // 11-19: unclamped background light estimate (red / blue, green / magenta) for the colour-light guidance
  };
  // What the shader is given. The estimates above change every 0.5 s (and snap on a big light change); applied as they are,
  // every layer covering the face (foundation most of all) stepped brighter or darker. The shown values glide instead.
  const shownLight = { color: [1, 1, 1], exposure: 1, skinMeanLum: TUNING.skinRefLum, dir: [0, 0.3, 0.95], strength: 1, conf: 0, sh: [1, 0, 0, 0, 0, 0, 0, 0, 0], t: 0 };
  function glideLight(now) {
    const w = clamp(light.colorConf, 0, 1);
    const target = TUNING.lightTrustHold && light.trusted ? light.trusted : [1 + w * (light.color[0] - 1), 1 + w * (light.color[1] - 1), 1 + w * (light.color[2] - 1)];
    const exposure = exposureFor(light.skinMeanLum);
    const dt = shownLight.t ? (now - shownLight.t) / 1000 : Infinity;
    shownLight.t = now;
    const k = dt === Infinity ? 1 : 1 - Math.exp(-Math.max(0, dt) / TUNING.lightDisplaySec);
    for (let j = 0; j < 3; j++) shownLight.color[j] += k * (target[j] - shownLight.color[j]);
    shownLight.exposure += k * (exposure - shownLight.exposure);
    shownLight.skinMeanLum += k * (light.skinMeanLum - shownLight.skinMeanLum);
    if (TUNING.lightDirGlide) {
      const kd = dt === Infinity ? 1 : 1 - Math.exp(-Math.max(0, dt) / TUNING.lightDirSec);
      const d = [0, 1, 2].map((j) => shownLight.dir[j] + kd * (light.dir[j] - shownLight.dir[j]));
      const dl = Math.hypot(d[0], d[1], d[2]) || 1;
      shownLight.dir = d.map((v) => v / dl);
      shownLight.strength += kd * (light.strength - shownLight.strength);
      shownLight.conf += kd * (light.dirConf - shownLight.conf);
      shownLight.sh = shownLight.sh.map((v, i) => v + kd * (light.sh[i] - v));
    }
    return shownLight;
  }
  // Skin tone for the shade suggestion: numbers only (AR_SPEC 1-4). The mean bare-skin color with the estimated light
  // color divided out, in Lab. Camera exposure is not undone (it cannot be without a reference), so L is approximate.
  let lastSkinToneAt = 0;
  function postSkinTone(now, nSkin) {
    if (now - lastSkinToneAt < TUNING.skinToneEveryMs || light.samples < 3 || nSkin < 30) return;
    lastSkinToneAt = now;
    const w = clamp(light.colorConf, 0, 1);
    const lc = [0, 1, 2].map((j) => 1 + w * (light.color[j] - 1));
    const lab = linToLab([0, 1, 2].map((j) => clamp(light.skinColor[j] / lc[j], 0, 1)));
    post({ type: 'skin_tone', lab: lab.map((v) => Math.round(v * 10) / 10), conf: Math.round(w * 100) / 100 });
  }
  // Viewport fractions include cover crop and pinch zoom; only the label crosses the bridge.
  let poseEnabled = false, lastPoseHint = null, pendingPoseHint = null, poseSince = 0;
  function clearPoseHint() {
    pendingPoseHint = null; poseSince = 0;
    if (lastPoseHint !== null) { lastPoseHint = null; post({ type: 'pose_hint', value: null }); }
  }
  function pickPoseHint(m, previous) {
    const p = TUNING.pose;
    if (m.height < (previous === 'closer' ? p.smallExit : p.small)) return 'closer';
    if (m.clipped || m.height > (previous === 'farther' ? p.largeExit : p.large)) return 'farther';
    if (Math.abs(m.yaw) > (previous === 'front' ? p.yawExit : p.yaw) ||
        Math.abs(m.pitch) > (previous === 'front' ? p.pitchExit : p.pitch)) return 'front';
    if (Math.abs(m.x) > (previous === 'center' ? p.edgeExit : p.edge) ||
        Math.abs(m.y) > (previous === 'center' ? p.edgeExit : p.edge)) return 'center';
    return null;
  }
  function postPoseHint(face, W, H, now) {
    const vw = canvas.clientWidth, vh = canvas.clientHeight;
    if (!vw || !vh) { clearPoseHint(); return; }
    const scale = Math.max(vw / W, vh / H) * viewZoom;
    const x = (i) => 0.5 + (face[i].x - 0.5) * W * scale / vw;
    const y = (i) => 0.5 + (face[i].y - 0.5) * H * scale / vh;
    const top = y(10), bottom = y(152), left = x(234), right = x(454);
    const height = Math.abs(bottom - top);
    // Ear depth difference approximates tan(yaw); nose position within forehead-to-chin approximates pitch.
    const yaw = (face[234].z - face[454].z) / Math.max(0.0001, Math.abs(face[234].x - face[454].x));
    const pitch = (y(1) - top) / Math.max(0.0001, bottom - top) - 0.55;
    const clipped = top < 0 || bottom > 1 || Math.min(left, right) < 0 || Math.max(left, right) > 1;
    const hint = pickPoseHint({ height, clipped, yaw, pitch, x: (left + right) / 2 - 0.5, y: (top + bottom) / 2 - 0.5 }, lastPoseHint);
    if (!hint) { clearPoseHint(); return; }
    if (hint === lastPoseHint) { pendingPoseHint = null; poseSince = 0; return; }
    if (lastPoseHint !== null) { lastPoseHint = null; post({ type: 'pose_hint', value: null }); }
    if (hint !== pendingPoseHint) { pendingPoseHint = hint; poseSince = now; return; }
    if (now - poseSince >= TUNING.pose.debounceMs) {
      lastPoseHint = hint; pendingPoseHint = null; post({ type: 'pose_hint', value: hint });
    }
  }
  let lastLightHint = undefined;
  function postLightHint() {
    let hint = null;
    if (light.blownFrac >= TUNING.blownFaceFraction) hint = 'blown';
    else if (light.colorSamples >= 1 && light.colorConf < 0.5) hint = 'low';
    if (hint === lastLightHint) return;
    lastLightHint = hint;
    post({ type: 'light_hint', value: hint });
  }
  // ── 11-19 Environment state: measures -> conditions with hysteresis -> one primary message (display rules in the app,
  // hooks/useArEnvMessage). The shader never reads this state; correction keeps using light.* (analysis and guidance apart).
  // Levels: degraded (works, accuracy limited) and ask (the user should change something); "auto" stays in the HUD only.
  // Low light and a low light-estimate confidence are separate conditions ('dark' vs 'estimating' = the old 'low').
  // Too close cuts the chin / brows off the frame, so it shares the first group with 'position' and wins on severity.
  const ENV_GROUPS = [['position', 'tooClose'], ['blown', 'backlight', 'dark'], ['motion'], ['turn', 'tooFar'], ['unevenLight'],
    ['warmLight', 'colorCast'], ['lightChanged'], ['estimating']];
  const ENV_LEVEL = { position: 'ask', blown: 'ask', backlight: 'ask', dark: 'ask', motion: 'ask', turn: 'ask', tooClose: 'ask',
    tooFar: 'ask', unevenLight: 'degraded', warmLight: 'degraded', colorCast: 'degraded', lightChanged: 'degraded', estimating: 'degraded' };
  const envState = { on: {}, since: {}, sev: {}, evals: 0, sentKey: '', camHoldUntil: 0 };
  let camSnapPending = false;
  // A camera setting the page changed (step 3-a): see TUNING.env.camSettleMs.
  // True while a camera setting change is settling (the hold plus its tail): light colour re-read every camResampleMs.
  function camSettling(now) {
    return now < envState.camHoldUntil + TUNING.env.camResampleTailMs;
  }
  function envCameraChanged(now) {
    envState.camHoldUntil = now + TUNING.env.camSettleMs;
    envRef.face = 0; envRef.ratio = 0; envRef.n = 0;
    light.snapColor = true;
    camSnapPending = true;
  }
  const envBg = { bits: null, w: 0, h: 0, at: -1 };   // last segmenter background (class 0) at the 128 px stats size
  const envRef = { face: 0, ratio: 0, n: 0 };   // this session's settled face brightness and bg/face ratio
  // 5-d: this session's settled skin brightness (light.skinMeanLum scale) the makeup exposure is measured against.
  const expRef = { skin: 0, n: 0, lostAt: 0, rb: 0 };   // rb = 6-2a: bare-skin red / blue of the camera at the same settled moments
  function exposureFor(skin) {
    const base = (v) => clamp(v / TUNING.skinRefLum, TUNING.exposureRange[0], TUNING.exposureRange[1]);
    if (expRef.n < 1 || !(skin < expRef.skin)) return base(skin);
    return base(expRef.skin) * Math.max(TUNING.env.expRef.floor, skin / expRef.skin);
  }
  // Highlighter / lip pearl follows the same drop (1 = no reference or not darker than it).
  function pearlExposure(skin) {
    if (expRef.n < 1 || !(skin < expRef.skin)) return 1;
    return Math.min(1, Math.max(TUNING.env.expRef.floor, skin / expRef.skin));
  }
  const envToneHist = new Float32Array(64);
  const envM = { tone: { black: 0, mid: 0, white: 0, hl: 0, shadow: 0, key: 0, dr: 0, gamma: 0 }, outIds: [], prevExp: 0, prevColor: [1, 1, 1], faceLum: NaN, bgLum: NaN, frameLum: NaN, lr: 1, eyeFrac: 0, eyePx: 0, out: 0, yaw: 0, pitch: 0, rb: 1, gm: 1 };
  const ENV_KEY_PTS = [33, 133, 263, 362, 70, 300, 61, 291, 0, 17, 152, 10];
  // One condition: holds its enter test enterMs to switch on, its exit test exitMs to switch off (hysteresis + dwell).
  function envStep(id, enter, exit, sev, now, enterMs) {
    const E = TUNING.env;
    const on = !!envState.on[id];
    envState.sev[id] = sev;
    if (on ? !exit : !enter) { envState.since[id] = -1; return on; }
    if (!(envState.since[id] >= 0)) envState.since[id] = now;
    if (now - envState.since[id] >= (on ? E.exitMs : (enterMs || E.enterMs))) { envState.on[id] = !on; envState.since[id] = -1; }
    return !!envState.on[id];
  }
  // The background mask the last segmenter call left, scaled to the stats frame (so the backlight ratio follows every
  // 0.5 s scene sample instead of the 1 s light-colour segmentation; no extra segmenter calls).
  function envKeepBackground(cat, mw, mh) {
    const sw = stats.width, sh = stats.height;
    if (!sw || !sh) return;
    if (!envBg.bits || envBg.bits.length !== sw * sh) envBg.bits = new Uint8Array(sw * sh);
    for (let y = 0; y < sh; y++) {
      const my = Math.floor((y * mh) / sh) * mw;
      for (let x = 0; x < sw; x++) envBg.bits[y * sw + x] = cat[my + Math.floor((x * mw) / sw)] === 0 ? 1 : 0;
    }
    envBg.w = sw; envBg.h = sh; envBg.at = performance.now();
  }
  // Scene measures from the 128 px stats frame sampleScene already read (no extra getImageData).
  function envMeasureScene(data, sw, sh, skinLum, skinIn, lumAt) {
    let fs = 0, fn = 0, bs = 0, bn = 0, ls = 0, es = 0, hl = 0, shd = 0;
    const bgOk = envBg.bits && envBg.w === sw && envBg.h === sh && performance.now() - envBg.at < 6000;
    // 11-19 tone values (research/env_eval lapa_env_eval.tone_of): 64-bin histogram of gamma-encoded luma Y' (0..255).
    const hist = envToneHist; hist.fill(0);
    for (let i = 0, p = 0; i < sw * sh; i += 2, p = i * 4) {
      const Y = lumOf(toLin(data[p] / 255), toLin(data[p + 1] / 255), toLin(data[p + 2] / 255));
      fs += Y; fn++;
      if (bgOk && envBg.bits[i]) { bs += Y; bn++; }
      const yp = 0.2126 * data[p] + 0.7152 * data[p + 1] + 0.0722 * data[p + 2];
      hist[Math.min(63, yp >> 2)]++;
      ls += Math.log(Y + 1e-4); es += yp;
      if (yp > 235) hl++; else if (yp < 16) shd++;
    }
    envM.frameLum = fn ? fs / fn : NaN;
    if (fn) {
      const pct = (q) => { let c = 0; for (let b = 0; b < 64; b++) { c += hist[b]; if (c >= q * fn) return (b + 0.5) * 4; } return 254; };
      const t = envM.tone;
      t.black = pct(0.02); t.mid = pct(0.5); t.white = pct(0.98);
      t.hl = hl / fn; t.shadow = shd / fn;
      t.key = Math.exp(ls / fn);
      t.dr = Math.log2(Math.max(toLin(t.white / 255), 1e-4) / Math.max(toLin(t.black / 255), 1e-3));
      const me = Math.min(Math.max(es / fn / 255, 1e-6), 0.999);
      t.gamma = Math.log(Math.max(fs / fn, 1e-6)) / Math.log(me);
    }
    envM.bgLum = bn > 0.05 * fn ? bs / bn : NaN;
    envM.faceLum = skinLum || NaN;
    // Left / right skin brightness split at the nose tip (landmark 1).
    const l = [], r = [];
    for (const i of skinIn) (sx[i] < sx[1] ? l : r).push(lumAt(sx[i], sy[i]));
    const lm = l.length > 20 ? trimmedMean(l) : null, rm = r.length > 20 ? trimmedMean(r) : null;
    envM.lr = lm && rm ? lm / rm : 1;
  }
  function envEvaluate(now, W, H) {
    const E = TUNING.env;
    // Geometry: head turn from the depth difference of the face edges (as the jaw skirt does), pitch from forehead / chin.
    envM.yaw = Math.atan((sz[234] - sz[454]) / Math.max(1e-4, Math.abs(sx[234] - sx[454]))) * 180 / Math.PI;
    envM.pitch = Math.atan((sz[10] - sz[152]) / Math.max(1e-4, Math.abs(sy[10] - sy[152]) * H / W)) * 180 / Math.PI + E.pitchOffset;
    envM.eyePx = Math.min(Math.hypot((sx[33] - sx[133]) * W, (sy[33] - sy[133]) * H), Math.hypot((sx[263] - sx[362]) * W, (sy[263] - sy[362]) * H));
    envM.eyeFrac = Math.hypot((sx[33] - sx[263]) * W, (sy[33] - sy[263]) * H) / Math.max(1, Math.min(W, H));
    let out = 0;
    envM.outIds = [];
    for (const i of ENV_KEY_PTS) if (sx[i] < 0.01 || sx[i] > 0.99 || sy[i] < 0.01 || sy[i] > 0.99) { out++; envM.outIds.push(i); }
    envM.out = out;
    envM.rb = light.rawRb;
    envM.gm = light.rawGm;
    const bl = envM.bgLum / Math.max(1e-4, envM.faceLum);
    // This session's settled reference (only while nothing is wrong): backlight is judged against it, not a fixed ratio.
    // A sample far from the reference (a light change under way) does not move it, or a slow turn to a window would be
    // absorbed before the dwell time passes.
    const nearRef = !envRef.n || (envM.faceLum > 0.75 * envRef.face && bl < 1.3 * envRef.ratio);
    // Away from it with nothing wrong (a new room), the reference follows slowly (about 15 s) instead.
    if (envState.evals >= E.readyEvals && !envPrimary() && !envState.on.backlight && Number.isFinite(bl) && envM.faceLum > 0) {
      const kr = !envRef.n ? 1 : nearRef ? 0.15 : 0.03;
      envRef.face += kr * (envM.faceLum - envRef.face);
      envRef.ratio += kr * (bl - envRef.ratio);
      envRef.n++;
    }
    // 5-d reference (TUNING.env.expRef): not while blown out, the light estimate moves, a camera change settles or the scene is dark.
    const XR = E.expRef, notDark = envM.frameLum > E.dark.frameLum[1] && (light.grain * Math.sqrt(Math.max(1e-4, light.skinMeanLum)) < E.dark.grainN[1] || light.grain < E.dark.grain[1]);   // the dark exit test
    if (expRef.lostAt) {
      if (now - expRef.lostAt > XR.keepMs) { expRef.skin = 0; expRef.n = 0; expRef.rb = 0; }
      expRef.lostAt = 0;
    }
    if (light.trustedLostAt) {
      if (now - light.trustedLostAt > TUNING.lightTrustKeepMs) light.trusted = null;
      light.trustedLostAt = 0;
    }
    if (envState.evals >= E.readyEvals && !envState.on.blown && !envState.on.lightChanged && now >= envState.camHoldUntil && notDark && light.samples > 0 && light.skinMeanLum > 0) {
      const k = !expRef.n ? 1 : light.skinMeanLum >= XR.nearFrac * expRef.skin ? XR.follow[0] : XR.follow[1];
      expRef.skin += k * (light.skinMeanLum - expRef.skin);
      expRef.n++;
      // 6-2a: the skin's red / blue reference (HUD only, no condition reads it): not while a colour light is flagged, follows only
      // small moves (a real colour change must not be absorbed).
      const rbNow = light.skinColor[0] / Math.max(1e-4, light.skinColor[2]);
      if (!envState.on.warmLight && !envState.on.colorCast && (!expRef.rb || (rbNow > 0.9 * expRef.rb && rbNow < 1.1 * expRef.rb))) expRef.rb += (expRef.rb ? 0.15 : 1) * (rbNow - expRef.rb);
    }
    const lr = Math.max(envM.lr, 1 / Math.max(1e-3, envM.lr));
    const turn = Math.max(Math.abs(envM.yaw) / E.turnDeg[0], Math.abs(envM.pitch) / E.pitchDeg[0]);
    const B = E.backlight;
    const relOk = envRef.n >= B.refEvals && envM.bgLum > B.bgLum;
    const backRel = relOk && envM.faceLum < B.faceDrop[0] * envRef.face && bl > B.ratioRise[0] * envRef.ratio;
    const backAbs = envM.faceLum < B.absFace && bl > B.absRatio && envM.bgLum > B.bgLum;
    const backOff = !(relOk && envM.faceLum < B.faceDrop[1] * envRef.face && bl > B.ratioRise[1] * envRef.ratio) && !backAbs;
    const bgOkCol = light.bgFraction >= E.bgMin;
    const gmMid = envM.gm > E.gmRange[0] && envM.gm < E.gmRange[1];
    const camHold = now < envState.camHoldUntil;
    envStep('position', out > 0, out === 0, out / ENV_KEY_PTS.length, now);
    envStep('tooClose', envM.eyeFrac > E.tooClose[0], envM.eyeFrac < E.tooClose[1], envM.eyeFrac / E.tooClose[0], now);
    envStep('tooFar', envM.eyePx < E.tooFar[0], envM.eyePx > E.tooFar[1], E.tooFar[0] / Math.max(1, envM.eyePx), now);
    envStep('turn', turn > 1, Math.abs(envM.yaw) < E.turnDeg[1] && Math.abs(envM.pitch) < E.pitchDeg[1], turn, now);
    // Speed only: the blur measure's resting value depends on the camera (a still, upscaled face read 2.28 in the headless
    // run), so it would hold the motion message on a still face; it keeps softening the edges as before.
    // Not before the start-up check: the speed starts at 1 when tracking begins.
    envStep('motion', envState.evals >= E.readyEvals && faceSpeed > E.motion.speed[0], faceSpeed < E.motion.speed[1], faceSpeed / E.motion.speed[0], now);
    envStep('blown', light.blownFrac > E.blown[0], light.blownFrac < E.blown[1], light.blownFrac / E.blown[0], now);
    envStep('backlight', backRel || backAbs, backOff, envRef.face / Math.max(1e-4, envM.faceLum), now);
    const grainN = light.grain * Math.sqrt(Math.max(1e-4, light.skinMeanLum));
    envStep('dark', envM.frameLum < E.dark.frameLum[0] || (grainN > E.dark.grainN[0] && light.grain > E.dark.grain[0]),
      envM.frameLum > E.dark.frameLum[1] && (grainN < E.dark.grainN[1] || light.grain < E.dark.grain[1]),
      Math.max(E.dark.frameLum[0] / Math.max(1e-4, envM.frameLum), grainN / E.dark.grainN[0]), now);
    const frontal = Math.abs(envM.yaw) < E.unevenMaxYaw;
    envStep('unevenLight', frontal && lr > E.uneven[0], !frontal || lr < E.uneven[1], lr / E.uneven[0], now, E.unevenEnterMs);
    envStep('warmLight', !camHold && bgOkCol && gmMid && envM.rb > E.warm[0], !(bgOkCol && gmMid && envM.rb > E.warm[1]), envM.rb / E.warm[0], now);
    envStep('colorCast', !camHold && bgOkCol && gmMid && envM.rb < E.cool[0], !(bgOkCol && gmMid && envM.rb < E.cool[1]), E.cool[0] / Math.max(1e-3, envM.rb), now);
    const tgtExp = exposureFor(light.skinMeanLum);
    // Re-adjusting = the light estimate itself still moving between two evaluations (exposure target or light colour);
    // the shown values glide only while makeup is drawn, so they are not the measure.
    let colGap = 0;
    for (let j = 0; j < 3; j++) colGap = Math.max(colGap, Math.abs(light.color[j] - envM.prevColor[j]));
    const moving = envM.prevExp > 0 && (Math.abs(tgtExp / envM.prevExp - 1) > E.lightChanged.exposure || colGap > E.lightChanged.color);
    envM.prevExp = tgtExp; envM.prevColor = light.color.slice();
    envStep('lightChanged', moving && !camHold, !moving, 1, now);
    envStep('estimating', light.colorSamples >= 1 && light.colorConf < E.estimating[0], light.colorConf > E.estimating[1], 1 - light.colorConf, now);
    envState.evals++;
    envPublish();
  }
  function envPrimary() {
    for (const g of ENV_GROUPS) {
      let best = null;
      for (const id of g) if (envState.on[id] && (!best || envState.sev[id] > envState.sev[best])) best = id;
      if (best) return best;
    }
    return null;
  }
  // Sends only a changed, settled state; the first one after readyEvals samples is the start-up check ('ready').
  function envPublish() {
    if (envState.evals < TUNING.env.readyEvals) return;
    const items = ENV_GROUPS.flat().filter((id) => envState.on[id]);
    const primary = envPrimary();
    const key = (primary || '-') + '|' + items.join(',');
    if (key === envState.sentKey) return;
    envState.sentKey = key;
    post({ type: 'env', primary, level: primary ? ENV_LEVEL[primary] : 'ok', items, ready: true });
  }
  function envReset() {
    const had = envState.sentKey;
    envState.on = {}; envState.since = {}; envState.sev = {}; envState.evals = 0; envState.sentKey = '';
    envRef.face = 0; envRef.ratio = 0; envRef.n = 0;
    if (light.trusted) light.trustedLostAt = performance.now();
    if (expRef.n) expRef.lostAt = performance.now();   // kept for TUNING.env.expRef.keepMs, cleared at the next evaluation after that
    if (had) post({ type: 'env', primary: null, level: 'ok', items: [], ready: false });
  }
  // ── Face-fit measurement (11-04): this person's ratios from the landmarks, frontal frames only, then frozen ──
  // Errors of the side jobs around the render (measure / repaint / shade) are counted and shown in the HUD; they never abort the frame.
  let guardErrors = 0, guardLast = '', renderErrors = 0, renderErrLast = '';
  // HUD 'eye' line (11-06 /ar-debug: look mascara and lashes not seen on the phone): which eye paint reached this page and
  // whether the eye canvas was drawn this frame. 'build' tells a stale Expo Go bundle apart from a renderer fault.
  const EYE_HUD_BUILD = '1204-seg-pose';
  const eyeDbg = { liner: '-', mascara: '-', lashes: 0, on: false, cw: 0, ch: 0 };
  // Blink (11-08): MediaPipe blendshape eyeBlinkRight/Left (0 open .. 1 closed) per EYE_LINES entry (0 = subject's right
  // eye, landmarks 33/133; 1 = left). NaN until the model returns blendshapes; drawing then falls back to the lid gap.
  // A light EMA only: a blink lasts ~100-150 ms, so a stronger filter would show the lash after the eye closed.
  const blink = [NaN, NaN];
  let detectMs = 0, shapesOn = true;   // createLandmarker starts with the blendshapes on
  function readBlink(result, t) {
    const cats = result && result.faceBlendshapes && result.faceBlendshapes[0] && result.faceBlendshapes[0].categories;
    if (!cats) { blink[0] = NaN; blink[1] = NaN; return; }
    let r = NaN, l = NaN;
    for (let i = 0; i < cats.length; i++) {
      const n = cats[i].categoryName;
      if (n === 'eyeBlinkRight') r = cats[i].score;
      else if (n === 'eyeBlinkLeft') l = cats[i].score;
    }
    const a = TUNING.blinkSmooth;
    blink[0] = Number.isNaN(blink[0]) || Number.isNaN(r) ? r : blink[0] + (r - blink[0]) * a;
    blink[1] = Number.isNaN(blink[1]) || Number.isNaN(l) ? l : blink[1] + (l - blink[1]) * a;
  }
  // 1 = fully open lashes, 0 = lids closed. A relaxed open eye reads ~0.1-0.3, a squint ~0.5, closed 0.8+.
  function blinkOpenness(idx) {
    const b = blink[idx];
    return Number.isNaN(b) ? 1 : clamp((TUNING.blinkClosed - b) / (TUNING.blinkClosed - TUNING.blinkOpen), 0, 1);
  }
  // Does this browser's 2D canvas keep a colour written with alpha 0? 'lost' = the old brow packing wiped liner/mascara.
  const alphaZeroColor = (() => {
    try {
      const t = document.createElement('canvas'); t.width = t.height = 1;
      const tc = t.getContext('2d');
      tc.putImageData(new ImageData(new Uint8ClampedArray([0, 200, 0, 0]), 1, 1), 0, 0);
      return tc.getImageData(0, 0, 1, 1).data[1] > 100 ? 'kept' : 'lost';
    } catch (e) { return 'n/a'; }
  })();
  function guard(label, fn) {
    try { return fn(); } catch (e) {
      guardErrors++; guardLast = label + ': ' + (e && e.message);
      if (guardErrors <= 3) console.error('AR ' + guardLast);
      return undefined;
    }
  }
  let faceFitAcc = null, faceFitState = null, faceFitSeenAt = 0, faceFitKey = 'default';
  let hlLayoutHud = 'off';   // HUD: the face type and regions the highlighter mask was last drawn with
  let faceFitMs = 0, faceFitUsed = '';   // HUD: how long the last measurement took and how many frames it used
  // default (nothing measured yet) / analyzing / personalized / fallback (no result in time: the default shading stays, retrying)
  let faceFitStatus = 'default';
  function setFaceFitStatus(st) {
    if (!TUNING.shadePersonalize || st === faceFitStatus) return;
    faceFitStatus = st;
    post({ type: 'face_fit_status', state: st });
  }
  function d3(a, b) { return Math.hypot(sx[a] - sx[b], sy[a] - sy[b], sz[a] - sz[b]); }
  // Only adds numbers: it never draws and never blocks the render (the shading is already on the screen when this runs).
  // W / H are the frame size in pixels, passed in by the render call: 11-06 they were read as globals, the ReferenceError aborted
  // every frame and the catch around the render swallowed it, so no shading was drawn at all.
  function faceFitStep(now, W, H) {
    if (faceFitState && now - faceFitSeenAt > 2500) { faceFitState = null; faceFitAcc = null; setFaceFitStatus('default'); } // someone else may be in front
    faceFitSeenAt = now;
    if (faceFitState) return;
    // A face that left mid-measurement starts over (else its old start time would trip the deadline at once).
    if (faceFitAcc && now - faceFitAcc.lastAt > 1000) faceFitAcc = null;
    // No result in time: keep the default shading, say so, and start a fresh window (a frontal glance later still personalizes).
    if (faceFitAcc && now - faceFitAcc.startAt > TUNING.faceFitGiveUpMs) { faceFitAcc = null; setFaceFitStatus('fallback'); }
    if (!faceFitAcc) faceFitAcc = { n: 0, startAt: now, lastAt: now, rejected: 0, loose: false, x: new Float64Array(468), y: new Float64Array(468), z: new Float64Array(468) };
    if (faceFitStatus === 'default') setFaceFitStatus('analyzing');
    const acc = faceFitAcc;
    acc.lastAt = now;
    const late = now - acc.startAt >= TUNING.faceFitDeadlineMs;
    acc.loose = late && acc.n < TUNING.faceFitMinFrames;
    // Pixel-scaled distances, like the offline fit (research/face_shape/features.py pose_ok): yaw by nose-to-ear, and head roll.
    const pd = (a, b) => Math.hypot((sx[a] - sx[b]) * W, (sy[a] - sy[b]) * H, (sz[a] - sz[b]) * W);
    const side = pd(1, 234) / Math.max(1e-6, pd(1, 454));
    const yawGate = acc.loose ? TUNING.faceFitYawLoose : TUNING.faceFitYaw;
    const roll = Math.abs(Math.atan2((sy[454] - sy[234]) * H, Math.abs((sx[454] - sx[234]) * W))) * 180 / Math.PI;
    const width = pd(234, 454);
    const frontal = side >= yawGate[0] && side <= yawGate[1] && roll <= (acc.loose ? TUNING.faceFitRollLooseDeg : TUNING.faceFitRollDeg) &&
      width > 1e-4 && pd(172, 397) > 1e-4;
    if (frontal) {
      // Landmarks centred on their mean and divided by the face width (pixels), so a head that drifts or moves closer between
      // frames does not smear the average. The features are ratios and angles, so this changes nothing else.
      let cx = 0, cy = 0, cz = 0;
      for (let i = 0; i < 468; i++) { cx += sx[i] * W; cy += sy[i] * H; cz += sz[i] * W; }
      cx /= 468; cy /= 468; cz /= 468;
      for (let i = 0; i < 468; i++) {
        acc.x[i] += (sx[i] * W - cx) / width; acc.y[i] += (sy[i] * H - cy) / width; acc.z[i] += (sz[i] * W - cz) / width;
      }
      acc.n++;
    } else acc.rejected++;
    if (!(acc.n >= TUNING.faceFitFrames || (late && acc.n >= TUNING.faceFitMinFrames))) return;
    const ax = new Float64Array(468), ay = new Float64Array(468), az = new Float64Array(468);
    for (let i = 0; i < 468; i++) { ax[i] = acc.x[i] / acc.n; ay[i] = acc.y[i] / acc.n; az[i] = acc.z[i] / acc.n; }
    const mean = faceShapeFeatures(ax, ay, az, 1, 1);
    faceFitMs = now - acc.startAt;
    faceFitUsed = acc.n + (acc.loose ? ' loose' : '');
    const ratios = { cheekWide: mean.cheekWide, faceLong: mean.faceLong };
    const out = faceFitFrom(ratios);
    const rounded = { cheekWide: Math.round(ratios.cheekWide * 100) / 100, faceLong: Math.round(ratios.faceLong * 100) / 100 };
    if (!TUNING.shadePersonalize) {
      // The shading stays the default one (no status, no shapeP for it). The face shape is still read for the highlighter
      // layout (11-11): the name goes to the app for its chips, the probability stays here (HUD).
      const hp = shapeProbs(TUNING.faceShapeModel, mean);
      let ht = 0;
      for (let k = 1; k < hp.length; k++) if (hp[k] > hp[ht]) ht = k;
      const hShape = TUNING.faceShapeModel.classes[ht];
      faceFitState = { ratios, fit: out.fit, rec: out.rec, shape: hShape, conf: hp[ht], probs: null };
      post({ type: 'face_fit', ratios: rounded, rec: out.rec, shape: hShape });
      return;
    }
    const probs = shapeProbs(TUNING.faceShapeModel, mean);
    let top = 0;
    for (let k = 1; k < probs.length; k++) if (probs[k] > probs[top]) top = k;
    const shape = TUNING.faceShapeModel.classes[top], conf = probs[top];
    out.fit.shapeP = probs;
    faceFitState = { ratios, fit: out.fit, rec: out.rec, shape, conf, probs };
    setFaceFitStatus('personalized');
    // Keys only: the probability stays on the device (HUD).
    post({ type: 'face_fit', ratios: rounded, rec: out.rec, shape });
  }
  let masks = null;
  let lastLightAt = 0;
  let lightMs = 0;
  let lastSegmentAt = -1e9;
  let lastFoundSegAt = -1e9;
  let segmentBusy = false;
  let foundSkinReady = false;
  let foundSkinW = 0;
  let foundSkinH = 0;
  let foundSkinBin = null;
  let foundSkinCat = null;
  let foundSkinPrev = null;
  let foundHairPrev = null;   // 11-17: head-hair class (1) per mask pixel, G channel of the skin texture (brow avoids fringe hair)
  let foundSkinRgba = null;
  const foundSkinStat = { cat: 0, prob: -1 }; // HUD: face-skin share of the frame (category / probability mask, -1 = not used)

  function trimmedMean(values) {
    if (!values.length) return null;
    values.sort((p, q) => p - q);
    const lo = Math.floor(values.length * 0.25), hi = Math.max(lo + 1, Math.ceil(values.length * 0.75));
    let s = 0;
    for (let i = lo; i < hi; i++) s += values[i];
    return s / (hi - lo);
  }
  function solve4(A, b) {
    const M = A.map((row, i) => row.concat([b[i]]));
    for (let col = 0; col < 4; col++) {
      let piv = col;
      for (let r = col + 1; r < 4; r++) if (Math.abs(M[r][col]) > Math.abs(M[piv][col])) piv = r;
      if (Math.abs(M[piv][col]) < 1e-9) return null;
      const tmp = M[col]; M[col] = M[piv]; M[piv] = tmp;
      for (let r = 0; r < 4; r++) {
        if (r === col) continue;
        const f = M[r][col] / M[col][col];
        for (let k = col; k < 5; k++) M[r][k] -= f * M[col][k];
      }
    }
    return M.map((row, i) => row[4] / row[i]);
  }
  function fitLight(samples, weights) {
    const A = [[0,0,0,0],[0,0,0,0],[0,0,0,0],[0,0,0,0]], b = [0,0,0,0];
    for (let n = 0; n < samples.length; n++) {
      const s = samples[n];
      const f = weights ? [weights[n], weights[n] * s[0], weights[n] * s[1], weights[n] * s[2]] : [1, s[0], s[1], s[2]];
      const g = [1, s[0], s[1], s[2]];
      for (let i = 0; i < 4; i++) { b[i] += f[i] * s[3]; for (let j = 0; j < 4; j++) A[i][j] += f[i] * g[j]; }
    }
    return solve4(A, b);
  }
  // Huber IRLS (TUNING.lightRobust): residual scale 1.4826 · median |r|, weight 1 inside c · scale, c · scale / |r| outside.
  function fitLightRobust(samples) {
    let fit = fitLight(samples);
    if (!fit) return null;
    let weights = samples.map(() => 1);
    for (let it = 0; it < TUNING.lightIrlsIters; it++) {
      const abs = samples.map((s) => Math.abs(s[3] - (fit[0] + fit[1] * s[0] + fit[2] * s[1] + fit[3] * s[2])));
      const scale = 1.4826 * abs.slice().sort((p, q) => p - q)[Math.floor(abs.length / 2)];
      if (!(scale > 1e-9)) break;
      const c = TUNING.lightHuberC * scale;
      weights = abs.map((v) => (v <= c ? 1 : c / v));
      fit = fitLight(samples, weights) || fit;
    }
    return { fit, weights };
  }
  // Real SH basis up to l = 2 at a unit normal (x, y, z). The shader's shE() uses the same constants.
  const shBasis = (x, y, z) => [0.282095, 0.488603 * y, 0.488603 * z, 0.488603 * x, 1.092548 * x * y, 1.092548 * y * z,
    0.315392 * (3 * z * z - 1), 1.092548 * x * z, 0.546274 * (x * x - y * y)];
  // Eigenvalues of a symmetric matrix (cyclic Jacobi), for the condition number of the normal equations.
  function symEigen(A) {
    const n = A.length, M = A.map((r) => r.slice());
    for (let sweep = 0; sweep < 12; sweep++) {
      let off = 0;
      for (let p = 0; p < n; p++) for (let q = p + 1; q < n; q++) off += M[p][q] * M[p][q];
      if (off < 1e-20) break;
      for (let p = 0; p < n; p++) for (let q = p + 1; q < n; q++) {
        if (Math.abs(M[p][q]) < 1e-15) continue;
        const th = (M[q][q] - M[p][p]) / (2 * M[p][q]);
        const t = (th >= 0 ? 1 : -1) / (Math.abs(th) + Math.sqrt(th * th + 1));
        const c = 1 / Math.sqrt(t * t + 1), s = t * c;
        for (let k = 0; k < n; k++) { const kp = M[k][p], kq = M[k][q]; M[k][p] = c * kp - s * kq; M[k][q] = s * kp + c * kq; }
        for (let k = 0; k < n; k++) { const pk = M[p][k], qk = M[q][k]; M[p][k] = c * pk - s * qk; M[q][k] = s * pk + c * qk; }
      }
    }
    return M.map((r, i) => r[i]);
  }
  // 'sh9' fit: brightness ≈ a + max(b·n, 0), Lambert under one light plus ambient. Samples facing away from the light take
  // the ambient only; the lit set is refound from the new b each round, with the Huber weights of fitLightRobust. A free
  // 9-term SH fit is ill-posed here: a selfie shows only the front of the face, so the l = 2 terms trade off against l = 0/1
  // (the direction drifts under frontal light and the lip volume gets too dark). The SH9 the shader uses is this model's
  // projection. Null when there are too few samples or the lit-set normal equations are ill-conditioned: keep the linear fit.
  function fitLightLambert(samples) {
    if (samples.length < TUNING.lightShMinSamples) return null;
    const rob = fitLightRobust(samples);
    if (!rob) return null;
    let fit = rob.fit, weights = rob.weights, cond = 0;
    const predict = (f) => samples.map((s) => f[0] + Math.max(f[1] * s[0] + f[2] * s[1] + f[3] * s[2], 0));
    for (let it = 0; it < TUNING.lightShIters; it++) {
      const A = [[0,0,0,0],[0,0,0,0],[0,0,0,0],[0,0,0,0]], b = [0,0,0,0];
      for (let n = 0; n < samples.length; n++) {
        const s = samples[n];
        const lit = fit[1] * s[0] + fit[2] * s[1] + fit[3] * s[2] > 0 ? 1 : 0;
        const g = [1, lit * s[0], lit * s[1], lit * s[2]];
        for (let i = 0; i < 4; i++) { b[i] += weights[n] * g[i] * s[3]; for (let j = 0; j < 4; j++) A[i][j] += weights[n] * g[i] * g[j]; }
      }
      const ev = symEigen(A).map(Math.abs);
      cond = Math.max(...ev) / Math.max(Math.min(...ev), 1e-12);
      if (!(cond <= TUNING.lightShMaxCond)) return null;
      const next = solve4(A, b);
      if (!next) return null;
      fit = next;
      const abs = predict(fit).map((p, n) => Math.abs(samples[n][3] - p));
      const scale = 1.4826 * abs.slice().sort((p, q) => p - q)[Math.floor(abs.length / 2)];
      if (scale > 1e-9) {
        const lim = TUNING.lightHuberC * scale;
        weights = abs.map((v) => (v <= lim ? 1 : lim / v));
      }
    }
    return { fit, weights, cond, pred: predict(fit) };
  }
  const SH_LAMBERT = [Math.PI, 2 * Math.PI / 3, 2 * Math.PI / 3, 2 * Math.PI / 3, Math.PI / 4, Math.PI / 4, Math.PI / 4, Math.PI / 4, Math.PI / 4];
  // SH9 irradiance coefficients of a + max(b·n, 0): a on Y0, the clamped cosine toward b as Â_l·Yᵢ(b̂)·|b| (Ramamoorthi &
  // Hanrahan 2001; Â_l = π, 2π/3, π/4).
  function lambertToSH(fit) {
    const bm = Math.hypot(fit[1], fit[2], fit[3]);
    const y = bm > 1e-9 ? shBasis(fit[1] / bm, fit[2] / bm, fit[3] / bm) : shBasis(0, 0, 1);
    const c = y.map((v, i) => bm * SH_LAMBERT[i] * v);
    c[0] += fit[0] / 0.282095;
    return c;
  }
  // Light by matching (after Perfect Corp US 11,030,798, studied for research): shade this face under a fixed set of
  // candidate lights, cast shadows of the nose, brows and lips included, and keep the candidates whose shading best
  // matches the camera. The straight-line fit above cannot see cast or attached shadows and pulls side light frontal.
  function lightGrid(azs, els) {
    const out = [];
    for (const el of els) {
      for (const az of azs) {
        const e = (el * Math.PI) / 180, a = (az * Math.PI) / 180;
        const d = [Math.sin(a) * Math.cos(e), Math.sin(e), Math.cos(a) * Math.cos(e)];
        if (d[2] >= 0.2) out.push(d);
      }
    }
    return out;
  }
  const LIGHT_CANDIDATES = lightGrid([-70, -45, -20, 0, 20, 45, 70], [-45, -20, 0, 20, 45, 65]);
  const LIGHT_REFINE = [-12, -8, -4, 0, 4, 8, 12]; // degrees around the coarse winner
  // Highest surface z (toward the viewer) per cell of an x/y grid over the face, from the triangles.
  function faceHeightGrid(pos, tris, res) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, zMax = -Infinity;
    for (let t = 0; t < tris.length; t++) {
      const v = tris[t] * 3;
      x0 = Math.min(x0, pos[v]); x1 = Math.max(x1, pos[v]);
      y0 = Math.min(y0, pos[v + 1]); y1 = Math.max(y1, pos[v + 1]);
      zMax = Math.max(zMax, pos[v + 2]);
    }
    const cell = Math.max(x1 - x0, y1 - y0, 1e-6) / res;
    const nx = Math.floor((x1 - x0) / cell) + 1, ny = Math.floor((y1 - y0) / cell) + 1;
    const h = new Float32Array(nx * ny).fill(-Infinity);
    for (let t = 0; t < tris.length; t += 3) {
      const a = tris[t] * 3, b = tris[t + 1] * 3, c = tris[t + 2] * 3;
      const ax = (pos[a] - x0) / cell, ay = (pos[a + 1] - y0) / cell;
      const bx = (pos[b] - x0) / cell, by = (pos[b + 1] - y0) / cell;
      const cx = (pos[c] - x0) / cell, cy = (pos[c + 1] - y0) / cell;
      const den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy);
      if (Math.abs(den) < 1e-9) continue;
      const i0 = Math.max(0, Math.ceil(Math.min(ax, bx, cx))), i1 = Math.min(nx - 1, Math.floor(Math.max(ax, bx, cx)));
      const j0 = Math.max(0, Math.ceil(Math.min(ay, by, cy))), j1 = Math.min(ny - 1, Math.floor(Math.max(ay, by, cy)));
      for (let j = j0; j <= j1; j++) {
        for (let i = i0; i <= i1; i++) {
          const w0 = ((by - cy) * (i - cx) + (cx - bx) * (j - cy)) / den;
          const w1 = ((cy - ay) * (i - cx) + (ax - cx) * (j - cy)) / den;
          const w2 = 1 - w0 - w1;
          if (w0 < -1e-4 || w1 < -1e-4 || w2 < -1e-4) continue;
          const z = w0 * pos[a + 2] + w1 * pos[b + 2] + w2 * pos[c + 2];
          if (z > h[j * nx + i]) h[j * nx + i] = z;
        }
      }
    }
    return { h, x0, y0, cell, nx, ny, zMax };
  }
  const HORIZON_BINS = 24;
  // Per vertex and side (azimuth bin), the steepest rise (Δz / x-y distance) of the face toward that side. Light d
  // reaches the vertex when its own rise d.z / |d.xy| is above it, so one march per side serves every candidate.
  function horizonSlopes(grid, pos, verts) {
    const out = new Float32Array(verts.length * HORIZON_BINS);
    const reach = Math.hypot(grid.nx, grid.ny) * grid.cell;
    for (let k = 0; k < verts.length; k++) {
      const v = verts[k] * 3, px = pos[v], py = pos[v + 1], pz = pos[v + 2] + grid.cell;
      for (let b = 0; b < HORIZON_BINS; b++) {
        const ang = (2 * Math.PI * b) / HORIZON_BINS, ux = Math.cos(ang), uy = Math.sin(ang);
        let top = -Infinity;
        for (let s = 2 * grid.cell; s < reach; s += grid.cell) {
          if ((grid.zMax - pz) / s <= top) break;
          const i = Math.round((px + ux * s - grid.x0) / grid.cell), j = Math.round((py + uy * s - grid.y0) / grid.cell);
          if (i < 0 || j < 0 || i >= grid.nx || j >= grid.ny) break;
          const slope = (grid.h[j * grid.nx + i] - pz) / s;
          if (slope > top) top = slope;
        }
        out[k * HORIZON_BINS + b] = top;
      }
    }
    return out;
  }
  // Coarse candidates, then a finer grid around the winner (the coarse step alone leaves ~8° error).
  // At most maxVerts evenly spaced vertices: the cost is per vertex and 0.5 s light updates must stay a few ms.
  function matchLight(grid, pos, nrm, verts, lums, spread, maxVerts) {
    const stride = Math.max(1, Math.ceil(verts.length / (maxVerts || verts.length)));
    const vs = verts.filter((_, k) => k % stride === 0), ls = lums.filter((_, k) => k % stride === 0);
    const hor = horizonSlopes(grid, pos, vs);
    const coarse = scoreLights(pos, nrm, vs, ls, hor, spread, LIGHT_CANDIDATES);
    if (!coarse) return null;
    const az = (Math.atan2(coarse.dir[0], coarse.dir[2]) * 180) / Math.PI;
    const el = (Math.asin(Math.max(-1, Math.min(1, coarse.dir[1]))) * 180) / Math.PI;
    const fine = lightGrid(LIGHT_REFINE.map((v) => az + v), LIGHT_REFINE.map((v) => el + v));
    return scoreLights(pos, nrm, vs, ls, hor, spread, fine) || coarse;
  }
  // brightness ≈ a + b · shading(candidate) per vertex; returns the blended best direction, its R² and peak a + b.
  function scoreLights(pos, nrm, verts, lums, hor, spread, candidates) {
    const n = verts.length;
    const shades = candidates.map((d) => {
      const s = new Float32Array(n);
      const r = Math.hypot(d[0], d[1]), rise = r < 1e-3 ? Infinity : d[2] / r;
      const bin = ((Math.round((Math.atan2(d[1], d[0]) / (2 * Math.PI)) * HORIZON_BINS) % HORIZON_BINS) + HORIZON_BINS) % HORIZON_BINS;
      for (let k = 0; k < n; k++) {
        const v = verts[k] * 3;
        const ndl = nrm[v] * d[0] + nrm[v + 1] * d[1] + nrm[v + 2] * d[2];
        s[k] = ndl > 0 && rise > hor[k * HORIZON_BINS + bin] ? ndl : 0;
      }
      return s;
    });
    const fitOn = (s, keep) => {
      let m = 0, sumX = 0, sumY = 0, sumXX = 0, sumXY = 0, sumYY = 0;
      for (const k of keep) { const x = s[k], y = lums[k]; m++; sumX += x; sumY += y; sumXX += x * x; sumXY += x * y; sumYY += y * y; }
      const vx = sumXX - (sumX * sumX) / m, vy = sumYY - (sumY * sumY) / m, cxy = sumXY - (sumX * sumY) / m;
      if (m < 3 || vx < 1e-9 || vy < 1e-12 || cxy <= 0) return null;
      const b = cxy / vx;
      return { a: (sumY - b * sumX) / m, b, r2: (cxy * cxy) / (vx * vy) };
    };
    const rank = (keep) => {
      let best = -1, fits = shades.map((s) => fitOn(s, keep));
      fits.forEach((f, c) => { if (f && (best < 0 || f.r2 > fits[best].r2)) best = c; });
      return { fits, best };
    };
    const all = [];
    for (let k = 0; k < n; k++) all.push(k);
    let { fits, best } = rank(all);
    if (best < 0) return null;
    // Drop the worst 20% (specular spots, hair, glasses) under the first winner, then rank again.
    const f0 = fits[best], s0 = shades[best];
    const resid = all.map((k) => Math.abs(lums[k] - (f0.a + f0.b * s0[k])));
    const cut = resid.slice().sort((p, q) => p - q)[Math.floor(n * 0.8)];
    ({ fits, best } = rank(all.filter((k) => resid[k] <= cut)));
    if (best < 0) return null;
    const top = fits[best];
    const dir = [0, 0, 0];
    fits.forEach((f, c) => {
      if (!f || f.r2 < top.r2 - 3 * spread) return;
      const w = Math.exp((f.r2 - top.r2) / spread);
      for (let j = 0; j < 3; j++) dir[j] += w * candidates[c][j];
    });
    const len = Math.hypot(dir[0], dir[1], dir[2]) || 1;
    return { dir: dir.map((v) => v / len), r2: top.r2, peak: top.a + top.b };
  }
  function ensureFoundSkinBuffers(w, h) {
    if (foundSkinW === w && foundSkinH === h && foundSkinBin && foundSkinCat) return;
    foundSkinW = w;
    foundSkinH = h;
    const n = w * h;
    foundSkinBin = new Uint8Array(n);
    foundSkinCat = new Uint8Array(n);
    foundSkinPrev = new Float32Array(n);
    foundHairPrev = new Float32Array(n);
    foundSkinRgba = new Uint8Array(n * 4);
    foundSkinReady = false;
  }
  // Cheek and chin landmarks inside the lower face (none on the lips or eyes): the mask is checked there for a hand or hair
  // covering the face, which turns the lower-face floor (TUNING.foundLowerFloor) off.
  const FOUND_COVER_PTS = [1, 2, 98, 327, 129, 358, 203, 423, 205, 425, 50, 280, 101, 330, 118, 347, 117, 346, 187, 411, 207, 427, 147, 376, 213, 433, 200, 199, 175, 396];
  const OCC_LIP_PTS = LIPS_OUTER;
  const OCC_EYE_PTS = EYES[0].contour.concat(EYES[1].contour);
  const OCC_CHEEK_PTS = [50, 280, 116, 345, 205, 425, 123, 352, 147, 376, 187, 411];
  let foundOcc = 0;
  // Jaw outline points per side (UV x < 0.5 first), for the jawline shading floor.
  const JAW_COVER_PTS = [[132, 58, 172, 136, 150, 149, 176, 148], [361, 288, 397, 365, 379, 378, 400, 377]];
  const jawOcc = [0, 0];
  const occGate = { lip: 1, eye: 1, cheek: 1 };
  let faceSpeed = 1, sceneChange = 99, prevStats = null, lastSceneAt = -1e9;   // sceneChange starts high: no "still" until two samples exist
  // Gap before the next skin mask call. Fast (foundSegEveryMs) at a good frame rate or before the first mask; at a low one a
  // still face in a still scene waits foundSegStillMs, anything else foundSegEveryLowFpsMs.
  function skinSegGap() {
    // 11-17: a mask wanted only for the brow fringe guard refreshes slower (fringe hair moves slowly; saves the frame rate).
    const browOnly = makeup.brow && !makeup.foundation && !makeup.contour && !(TUNING.makeupOcclusion && occMakeupOn());
    if (browOnly && foundSkinReady) return Math.max(TUNING.browSegEveryMs, fps >= TUNING.segmentMinFps ? 0 : TUNING.foundSegEveryLowFpsMs);
    // 11-17 v6 (user: 13~17 fps with the eyeshadow alone; headless: the occlusion segmenter was most of the frame): with
    // eye zones only, the hand / hair occlusion mask refreshes at most every eyeSegEveryMs (a hand over the eye shows a
    // little later), never faster than the low-fps rule below.
    // 12-02 (PERF-AR-01, phone 22-24 fps with one lip): any colour makeup without foundation / contour needs the mask for
    // the occlusion gates only, so lips and cheeks use the same pace (glideOcc scales its step to the longer gap).
    const occOnly = !makeup.contour && !makeup.foundation;
    if (occOnly && foundSkinReady) {
      // 12-02 (PERF-AR-01): the CPU segmenter worker takes 0.5-0.7 s a call on a Flip6; back to back it kept one core busy
      // and the phone heated into throttling within half a minute (27 → 22 fps). The occlusion mask waits segWorkerEveryMs there.
      if (segWorker.ready && TUNING.segWorkerDelegate === 'CPU') return TUNING.segWorkerEveryMs;
      const still = faceSpeed < TUNING.faceStillSpeed && sceneChange < TUNING.sceneStillDiff;
      return Math.max(TUNING.eyeSegEveryMs, fps >= TUNING.segmentMinFps ? 0 : still ? TUNING.foundSegStillMs : TUNING.foundSegEveryLowFpsMs);
    }
    if (fps >= TUNING.segmentMinFps || !foundSkinReady) return TUNING.foundSegEveryMs;
    return faceSpeed < TUNING.faceStillSpeed && sceneChange < TUNING.sceneStillDiff ? TUNING.foundSegStillMs : TUNING.foundSegEveryLowFpsMs;
  }
  let segCount = 0, segPerSec = 0;   // HUD: segmentation calls in the last second
  let foundSegMs = 0;   // moving mean of one segmentation call, ms (HUD)
  // Selfie multiclass: 0 bg, 1 hair, 2 body, 3 face skin, 4 clothes, 5 accessory.
  function applyFoundSkinMask(mask, conf, categoryPixels) {
    if (!mask || !renderer) return;
    const mw = mask.width, mh = mask.height, cat = categoryPixels || mask.getAsUint8Array();
    ensureFoundSkinBuffers(mw, mh);
    const n = mw * mh;
    let prob = null;
    try { prob = conf && conf[3] && conf[3].width === mw ? conf[3].getAsFloat32Array() : null; } catch (e) { prob = null; }
    // Some Android WebViews read the GPU confidence texture back as zeros: the whole face then reads as "no skin" and the
    // foundation vanishes. Use the probabilities only while they agree with the category mask's face-skin area.
    let catSkin = 0, probSkin = 0;
    for (let i = 0; i < n; i++) { if (cat[i] === 3) catSkin++; if (prob && prob[i] > 0.5) probSkin++; }
    if (prob && probSkin < 0.5 * catSkin) prob = null;
    foundSkinStat.cat = catSkin / n; foundSkinStat.prob = prob ? probSkin / n : -1;
    foundSkinCat.set(cat);
    if (prob) {
      // Soft skin share: smoothstep over the face-skin probability, then also zero where hair (1) clearly wins.
      const lo = TUNING.foundSkinProb[0], hi = TUNING.foundSkinProb[1];
      for (let i = 0; i < n; i++) {
        const t = Math.min(1, Math.max(0, (prob[i] - lo) / (hi - lo)));
        foundSkinBin[i] = Math.round(t * t * (3 - 2 * t) * (cat[i] === 1 ? 0 : 1) * 255);
      }
    } else {
      for (let i = 0; i < n; i++) foundSkinBin[i] = cat[i] === 3 ? 255 : 0;
    }
    // Is the lower face uncovered? The share of cheek / chin landmarks (current frame) that this fresh mask calls skin.
    let hit = 0;
    const MX = segPose ? segPose.sx : sx, MY = segPose ? segPose.sy : sy;   // landmarks of the mask's own frame
    for (const i of FOUND_COVER_PTS) {
      const px = clamp(Math.floor(MX[i] * mw), 0, mw - 1), py = clamp(Math.floor(MY[i] * mh), 0, mh - 1);
      if (foundSkinBin[py * mw + px] > 127) hit++;
    }
    foundOcc = smooth01(TUNING.foundOccCover[0], TUNING.foundOccCover[1], hit / FOUND_COVER_PTS.length);
    updateJawOcc(mw, mh);
    const first = !foundSkinReady;
    for (let i = 0; i < n; i++) {
      const next = foundSkinBin[i];
      const keep = first ? 0 : (next >= foundSkinPrev[i] ? TUNING.foundSegMixRise : TUNING.foundSegMix);
      const mixed = foundSkinPrev[i] * keep + next * (1 - keep);
      foundSkinPrev[i] = mixed;
      const v = mixed < 0 ? 0 : mixed > 255 ? 255 : mixed;
      const hk = first ? 0 : TUNING.foundSegMix;
      foundHairPrev[i] = foundHairPrev[i] * hk + (cat[i] === 1 ? 255 : 0) * (1 - hk);
      foundSkinRgba[i * 4] = v;
      foundSkinRgba[i * 4 + 1] = foundHairPrev[i];
      foundSkinRgba[i * 4 + 2] = v;
      foundSkinRgba[i * 4 + 3] = 255;
    }
    foundSkinReady = true;
    // A worker mask sent while no face was tracked has no pose of its own: no warp rather than the wrong one.
    if (hasFace && (segPose || !segWorker.ready)) snapSegPos(); else segWarpReady = false;
    updateOccGates(mw, mh, cat);
    renderer.uploadFoundSkin(foundSkinRgba, mw, mh);
  }
  // Jawline floor per side (uJawFloor): the fresh mask must call every jaw point (pulled 15% toward the cheek, off the
  // mask's soft rim) face skin before the floor turns on; hair or a hand over that jaw turns it off at the next mask.
  function updateJawOcc(mw, mh) {
    const MX = segPose ? segPose.sx : sx, MY = segPose ? segPose.sy : sy;
    for (let side = 0; side < 2; side++) {
      const cheek = side ? 280 : 50;
      let hit = 0;
      for (const i of JAW_COVER_PTS[side]) {
        const qx = MX[i] + (MX[cheek] - MX[i]) * 0.15, qy = MY[i] + (MY[cheek] - MY[i]) * 0.15;
        const px = clamp(Math.floor(qx * mw), 0, mw - 1), py = clamp(Math.floor(qy * mh), 0, mh - 1);
        if (foundSkinBin[py * mw + px] > 127) hit++;
      }
      jawOcc[side] = smooth01(0.8, 1.0, hit / JAW_COVER_PTS[side].length);
    }
  }
  function occMakeupOn() {
    return !!(makeup.lip || makeup.lipCare || makeup.blush || makeup.eyeshadow || makeup.eyeliner || makeup.mascara || makeup.highlighter || makeup.contour);
  }
  function wantSkinMask() {
    const jawline = !!makeup.contour;
    // 11-17: the brow uses the hair class to leave fringe hair that falls over it uncoloured.
    return !!(makeup.foundation || jawline || makeup.brow || (TUNING.makeupOcclusion && occMakeupOn()));
  }
  function occPointOk(cat, allowAccessory) {
    return cat === 3 || (allowAccessory && cat === 5);
  }
  function occVisShare(pts, cat, mw, mh, allowAccessory) {
    let hit = 0;
    const MX = segPose ? segPose.sx : sx, MY = segPose ? segPose.sy : sy;
    for (const i of pts) {
      const px = clamp(Math.floor(MX[i] * mw), 0, mw - 1), py = clamp(Math.floor(MY[i] * mh), 0, mh - 1);
      if (occPointOk(cat[py * mw + px], allowAccessory)) hit++;
    }
    return hit / Math.max(1, pts.length);
  }
  // occGlide is the step per foundSegEveryMs; a mask that came after a longer gap takes the step those masks would have
  // taken together, so a hand over the mouth clears the paint as fast at the 400 ms pace as at 120 ms.
  let occGlideK = TUNING.occGlide, occMaskAt = -1;
  function glideOcc(key, vis) {
    const g = smooth01(TUNING.occCover[0], TUNING.occCover[1], vis);
    occGate[key] += occGlideK * (g - occGate[key]);
  }
  function updateOccGates(mw, mh, cat) {
    if (!TUNING.makeupOcclusion) { occGate.lip = occGate.eye = occGate.cheek = 1; return; }
    const t = performance.now();
    // Up to 13 steps: a 1.5 s worker gap (segWorkerEveryMs) still moves the gate as far as 120 ms masks would have.
    const steps = occMaskAt < 0 ? 1 : clamp((t - occMaskAt) / TUNING.foundSegEveryMs, 1, 13);
    occMaskAt = t;
    occGlideK = 1 - Math.pow(1 - TUNING.occGlide, steps);
    glideOcc('lip', occVisShare(OCC_LIP_PTS, cat, mw, mh, false));
    glideOcc('eye', occVisShare(OCC_EYE_PTS, cat, mw, mh, true));
    glideOcc('cheek', occVisShare(OCC_CHEEK_PTS, cat, mw, mh, false));
  }
  // Background sums for the light color: pixels of segmenter class 0, blown-out and dark ones excluded. Gray World adds the
  // pixels; with TUNING.lightColorEdge, Gray-Edge (van de Weijer, Gevers & Gijsenij 2007: first order, Minkowski p = 1, no
  // blur beyond the 128 px frame) adds per channel |difference| to the right and lower neighbour when both pass.
  function bgColorSums(cat, mw, mh, data, sw, sh) {
    let r = 0, g = 0, bl = 0, n = 0, er = 0, eg = 0, eb = 0;
    const edge = TUNING.lightColorEdge;
    const lin = edge ? new Float32Array(sw * sh * 3).fill(-1) : null;
    for (let y = 0; y < sh; y++) {
      for (let x = 0; x < sw; x++) {
        if (cat[Math.floor((y * mh) / sh) * mw + Math.floor((x * mw) / sw)] !== 0) continue;
        const q = (y * sw + x) * 4;
        const R = toLin(data[q] / 255), G = toLin(data[q + 1] / 255), B = toLin(data[q + 2] / 255);
        if (Math.max(R, G, B) > TUNING.clipLin || lumOf(R, G, B) < TUNING.darkLum) continue;
        r += R; g += G; bl += B; n++;
        if (edge) { const i = (y * sw + x) * 3; lin[i] = R; lin[i + 1] = G; lin[i + 2] = B; }
      }
    }
    if (edge) {
      for (let y = 0; y < sh; y++) {
        for (let x = 0; x < sw; x++) {
          const i = (y * sw + x) * 3;
          if (lin[i] < 0) continue;
          for (const j of [x + 1 < sw ? i + 3 : -1, y + 1 < sh ? i + sw * 3 : -1]) {
            if (j < 0 || lin[j] < 0) continue;
            er += Math.abs(lin[j] - lin[i]); eg += Math.abs(lin[j + 1] - lin[i + 1]); eb += Math.abs(lin[j + 2] - lin[i + 2]);
          }
        }
      }
    }
    return { r, g, bl, n, er, eg, eb };
  }
  // 12-02 (PERF-AR-01, phone: one call stood the frame still 130-160 ms): the six confidence masks (one per class) are read
  // only for the soft face-skin edge (foundation, contour, brow fringe, highlighter forehead). Lips, cheeks and eyes need
  // the category mask alone for their occlusion gates, so the segmenter stops making the confidence masks then.
  let segConfOn = true;
  let segDelegateUsed = '-', segLightN = 0, segLightPerSec = 0;   // HUD: segmenter delegate, light-colour calls per second
  function segWantsConfidence() {
    return !!(makeup.foundation || makeup.contour || makeup.brow || makeup.highlighter);
  }
  function runSegmenter(now, forLight, forSkin) {
    // A worker result that never came back must not stop the masks for good.
    if (segWorker.ready && segmentBusy && performance.now() - segWorker.sentAt > 2000) { segmentBusy = false; segWorker.errors++; }
    if (!segmenter || segmentBusy || (!forLight && !forSkin)) return;
    const wantConf = segWantsConfidence();
    if (!segWorker.ready && wantConf !== segConfOn && typeof segmenter.setOptions === 'function') {
      // The graph is rebuilt with the new outputs; this call waits for it and the next due call segments.
      segConfOn = wantConf;
      segmentBusy = true;
      Promise.resolve()
        .then(() => segmenter.setOptions({ outputConfidenceMasks: wantConf }))
        .catch(() => { /* keep whatever outputs the segmenter has */ })
        .then(() => { segmentBusy = false; });
      return;
    }
    const lightSnap = forLight ? statsCtx.getImageData(0, 0, stats.width, stats.height) : null;
    segmentBusy = true;
    segCount++;
    if (forLight) { lastSegmentAt = now; segLightN++; }
    if (forSkin) lastFoundSegAt = now;
    const segT0 = performance.now();
    const onResult = (result) => {
        segmentBusy = false;
        const mask = result.categoryMask;
        if (!mask) return;
        let categoryPixels;
        try {
          const pixels = mask.getAsUint8Array();
          categoryPixels = pixels;
          envKeepBackground(pixels, mask.width, mask.height);
        } catch (e) { /* backlight ratio is best-effort */ }
        if (forSkin && wantSkinMask()) applyFoundSkinMask(mask, result.confidenceMasks, categoryPixels);
        if (!forLight || !lightSnap) return;
        const mw = mask.width, mh = mask.height, cat = categoryPixels || mask.getAsUint8Array();
        const sw = lightSnap.width, sh = lightSnap.height;
        const sums = bgColorSums(cat, mw, mh, lightSnap.data, sw, sh);
        const r = sums.r, g = sums.g, bl = sums.bl, n = sums.n;
        light.bgFraction = n / (sw * sh);
        const Y = lumOf(r, g, bl);
        if (n > 0 && Y > 0) {
          const lo = TUNING.lightColorClamp[0], hi = TUNING.lightColorClamp[1];
          let est = [r / Y, g / Y, bl / Y];
          let chroma = Math.max(r, g, bl) / Math.max(1e-6, Math.min(r, g, bl));
          light.colorEdgeW = 0;
          const eY = lumOf(sums.er, sums.eg, sums.eb);
          if (TUNING.lightColorEdge && eY > 0) {
            const w = light.bgFraction < TUNING.bgMinFraction || chroma > TUNING.bgMaxChroma ? TUNING.lightColorEdgeMix[1] : TUNING.lightColorEdgeMix[0];
            const edge = [sums.er / eY, sums.eg / eY, sums.eb / eY];
            est = est.map((v, j) => v + w * (edge[j] - v));
            chroma = Math.max(est[0], est[1], est[2]) / Math.max(1e-6, Math.min(est[0], est[1], est[2]));
            light.colorEdgeW = w;
          }
          // As measured (the env condition's 1.5 s hold is the smoothing).
          light.rawRb = est[0] / Math.max(1e-4, est[2]);
          light.rawGm = est[1] / Math.max(1e-4, 0.5 * (est[0] + est[2]));
          const c = [clamp(est[0], lo, hi), clamp(est[1], lo, hi), clamp(est[2], lo, hi)];
          const cy = lumOf(c[0], c[1], c[2]);
          const snap = light.snapColor;
          const kc = light.colorSamples++ === 0 || snap ? 1 : wbLocked ? TUNING.lightSmoothing : TUNING.lightSmoothingAuto;
          if (snap) light.snapColor = false;
          // Step 3-a: after a camera setting change the shown light jumps to this sample too (no 0.6 s glide from the old one).
          if (snap && camSnapPending) { camSnapPending = false; shownLight.t = 0; }
          let delta = 0;
          for (let j = 0; j < 3; j++) {
            const d = c[j] / cy - light.color[j];
            delta = Math.max(delta, Math.abs(d));
            light.color[j] += kc * d;
          }
          light.colorDelta = delta;
          const ok = light.bgFraction >= TUNING.bgMinFraction && chroma <= TUNING.bgMaxChroma ? 1 : 0;
          light.colorConf += kc * (ok - light.colorConf);
          if (snap) light.trusted = null;   // the skin colour jumped: the light changed, the old trusted colour is stale
          if (ok && light.colorConf > 0.5) light.trusted = light.color.slice();
        }
        postLightHint();
      };
    if (segWorker.ready) { sendSegWorker(onResult); return; }
    try {
      segmenter.segmentForVideo(video, now, onResult);
      // The call (and its callback) runs on this thread: this is how long the frame stood still for it (HUD "seg").
      const segMs = performance.now() - segT0;
      foundSegMs = foundSegMs ? foundSegMs + 0.2 * (segMs - foundSegMs) : segMs;
    } catch (e) { segmentBusy = false; }
  }
  function lightSegDue(now) {
    const segEvery = wbLocked ? TUNING.segmentEveryMs : TUNING.segmentEveryMsAuto;
    return light.snapColor || (camSettling(now) && now - lastSegmentAt >= TUNING.env.camResampleMs) ||
      (now - lastSegmentAt > segEvery && (lastSegmentAt < 0 || fps >= TUNING.segmentMinFps));
  }
  function sampleScene(now, W, H) {
    const t0 = performance.now();
    const sw = 128, sh = Math.max(1, Math.round((128 * H) / W));
    if (stats.width !== sw || stats.height !== sh) { stats.width = sw; stats.height = sh; }
    statsCtx.drawImage(frameSrc || video, 0, 0, sw, sh);
    const data = statsCtx.getImageData(0, 0, sw, sh).data;
    const linAt = (nx, ny) => {
      const x = clamp(Math.round(nx * sw), 0, sw - 1), y = clamp(Math.round(ny * sh), 0, sh - 1);
      const k = (y * sw + x) * 4;
      return [toLin(data[k] / 255), toLin(data[k + 1] / 255), toLin(data[k + 2] / 255)];
    };
    const lumAt = (nx, ny) => { const c = linAt(nx, ny); return lumOf(c[0], c[1], c[2]); };
    // Same redness measure as the shader: (r - g) / (r + g + b) in linear RGB.
    const redAt = (nx, ny) => { const c = linAt(nx, ny); return (c[0] - c[1]) / (c[0] + c[1] + c[2] + 1e-4); };
    // First sample is taken as-is so the defaults never show (e.g. over-bright lip highlights at start).
    // How much the whole (128 px) frame changed since the last sample: a hand or hair entering shows here for free.
    if (prevStats && prevStats.length === data.length) {
      let sum = 0, cnt = 0;
      for (let q = 0; q < data.length; q += 16) { sum += Math.abs(data[q + 1] - prevStats[q + 1]); cnt++; }
      sceneChange = sum / Math.max(1, cnt);
    } else prevStats = new Uint8ClampedArray(data.length);
    prevStats.set(data);
    const k = light.samples++ === 0 ? 1 : TUNING.lightSmoothing;

    // Lip body samples: lerp outer→inner lip line, skip mouth corners (indices 0 and 10).
    // Mesh vertices inside the lip mask can hit the open mouth or a highlight and flatten shading.
    const lipBody = [];
    for (let i = 0; i < LIPS_OUTER.length; i++) {
      if (i === 0 || i === 10) continue;
      const ox = sx[LIPS_OUTER[i]], oy = sy[LIPS_OUTER[i]];
      const ix = sx[LIPS_INNER[i]], iy = sy[LIPS_INNER[i]];
      for (const t of [1 / 3, 0.5, 2 / 3]) lipBody.push([ox + t * (ix - ox), oy + t * (iy - oy)]);
    }
    const lipLum = trimmedMean(lipBody.map((p) => lumAt(p[0], p[1])));
    // Upper lip = outer/inner indices 1..9, lower = 11..19 (3 samples each, corners skipped).
    const upperLum = trimmedMean(lipBody.slice(0, 27).map((p) => lumAt(p[0], p[1])));
    const lowerLum = trimmedMean(lipBody.slice(27).map((p) => lumAt(p[0], p[1])));
    if (upperLum && lowerLum) light.lipUpLow += k * (upperLum / lowerLum - light.lipUpLow);
    // Close-ups cut the face off: a vertex outside the frame would read the edge pixel and skew the
    // light (10-25: highlights on the lower rim of the lower lip, "light from below").
    const inFrame = (i) => sx[i] > 0.01 && sx[i] < 0.99 && sy[i] > 0.01 && sy[i] < 0.99;
    const skinIn = masks.skinVerts.filter((i) => meshNrm[i * 3 + 2] >= 0.35 && inFrame(i));
    const samples = [];
    for (const i of skinIn) {
      samples.push([meshNrm[i * 3], meshNrm[i * 3 + 1], meshNrm[i * 3 + 2], lumAt(sx[i], sy[i])]);
    }
    let blownN = 0;
    for (const i of skinIn) {
      const c = linAt(sx[i], sy[i]);
      if (Math.max(c[0], c[1], c[2]) > TUNING.clipLin) blownN++;
    }
    if (skinIn.length) light.blownFrac += k * (blownN / skinIn.length - light.blownFrac);
    const skinLum = trimmedMean(samples.map((s) => s[3]));
    if (lipLum) light.lipMeanLum += k * (lipLum - light.lipMeanLum);
    try {
      const cam = measureCamera(W, H);
      light.grain += k * (cam.grain - light.grain);
      light.blur += k * (cam.blur - light.blur);
    } catch (e) { /* grain and blur are best-effort */ }
    // Bare-lip color as the camera sees it (linear RGB): the layer below the virtual lipstick.
    const lipCols = lipBody.map((p) => linAt(p[0], p[1]));
    const lipColor = [0, 1, 2].map((j) => trimmedMean(lipCols.map((c) => c[j])));
    if (lipColor.every((v) => v !== null)) {
      for (let j = 0; j < 3; j++) light.lipColor[j] += k * (lipColor[j] - light.lipColor[j]);
    }
    const lipRed = trimmedMean(lipBody.map((p) => redAt(p[0], p[1])));
    const skinRed = trimmedMean(skinIn.map((i) => redAt(sx[i], sy[i])));
    if (lipRed !== null) light.lipRed += k * (lipRed - light.lipRed);
    if (skinRed !== null) light.skinRed += k * (skinRed - light.skinRed);
    if (skinLum) light.skinMeanLum += k * (skinLum - light.skinMeanLum);
    try { envMeasureScene(data, sw, sh, skinLum, skinIn, lumAt); } catch (e) { /* environment measures are best-effort */ }
    // Bare-skin color: the reference below paint that crosses the lip line onto the skin (overlip).
    const skinCols = skinIn.map((i) => linAt(sx[i], sy[i]));
    const skinColor = [0, 1, 2].map((j) => trimmedMean(skinCols.map((c) => c[j])));
    if (skinColor.every((v) => v !== null)) {
      for (let j = 0; j < 3; j++) light.skinColor[j] += k * (skinColor[j] - light.skinColor[j]);
      const lab = linToLab(light.skinColor);
      if (light.refSkinLab && cie76(lab, light.refSkinLab) > TUNING.lightChangeDelta) light.snapColor = true;
      light.refSkinLab = lab;
      postSkinTone(now, skinIn.length);
    }

    // Direction and strength only (skin color is not used): brightness ≈ a + b·n, refit without outliers.
    if (samples.length >= 30) {
      let fit = fitLight(samples);
      if (fit) {
        let r2, mean;
        if (TUNING.lightRobust) {
          const rob = fitLightRobust(samples);
          fit = rob.fit;
          let sumW = 0, sumY = 0, ssRes = 0, ssTot = 0;
          samples.forEach((s, i) => { sumW += rob.weights[i]; sumY += rob.weights[i] * s[3]; });
          mean = sumY / sumW;
          samples.forEach((s, i) => {
            const pred = fit[0] + fit[1] * s[0] + fit[2] * s[1] + fit[3] * s[2];
            ssRes += rob.weights[i] * (s[3] - pred) * (s[3] - pred);
            ssTot += rob.weights[i] * (s[3] - mean) * (s[3] - mean);
          });
          r2 = ssTot > 1e-9 ? 1 - ssRes / ssTot : 0;
        } else {
          const resid = samples.map((s) => Math.abs(s[3] - (fit[0] + fit[1] * s[0] + fit[2] * s[1] + fit[3] * s[2])));
          const cut = resid.slice().sort((p, q) => p - q)[Math.floor(resid.length * 0.8)];
          const kept = samples.filter((_, i) => resid[i] <= cut);
          fit = fitLight(kept) || fit;
          let ssRes = 0, ssTot = 0;
          mean = kept.reduce((s, v) => s + v[3], 0) / kept.length;
          for (const s of kept) {
            const pred = fit[0] + fit[1] * s[0] + fit[2] * s[1] + fit[3] * s[2];
            ssRes += (s[3] - pred) * (s[3] - pred);
            ssTot += (s[3] - mean) * (s[3] - mean);
          }
          r2 = ssTot > 1e-9 ? 1 - ssRes / ssTot : 0;
        }
        if (TUNING.lightModel === 'sh9') {
          // fit keeps the linear layout [a, b]: the direction, strength (a + |b|, the brightness toward the light) and
          // confidence code below is shared. R² is the Lambert fit's.
          const lam = fitLightLambert(samples);
          light.shUsed = !!lam;
          if (lam) {
            fit = lam.fit;
            light.shCond = lam.cond;
            let sumW = 0, sumY = 0, ssRes = 0, ssTot = 0;
            samples.forEach((s, i) => { sumW += lam.weights[i]; sumY += lam.weights[i] * s[3]; });
            mean = sumY / sumW;
            samples.forEach((s, i) => {
              ssRes += lam.weights[i] * (s[3] - lam.pred[i]) * (s[3] - lam.pred[i]);
              ssTot += lam.weights[i] * (s[3] - mean) * (s[3] - mean);
            });
            r2 = ssTot > 1e-9 ? 1 - ssRes / ssTot : 0;
          }
          const c = lambertToSH(fit);
          light.sh = light.sh.map((v, i) => v + k * (c[i] - v));
          const directional = clamp(Math.hypot(c[1], c[2], c[3]) / Math.max(Math.abs(c[0]), 1e-6), 0, 1);
          light.shDirectional += k * (directional - light.shDirectional);
        }
        // Directional part relative to the mean skin brightness: does not shrink on dark skin the way absolute differences do.
        light.fitR2 = r2;
        light.fitRel = Math.hypot(fit[1], fit[2], fit[3]) / Math.max(mean, 1e-6);
        let dx = fit[1], dy = fit[2], dz = Math.max(fit[3], 0);
        let mag = Math.hypot(dx, dy, dz), peak = fit[0] + mag;
        const match = TUNING.lightMatch
          ? matchLight(faceHeightGrid(scr, FACE_TRIANGLES, TUNING.lightMatchGrid), scr, meshNrm, skinIn, samples.map((s) => s[3]),
            TUNING.lightMatchSpread, TUNING.lightMatchMaxVerts)
          : null;
        light.matchR2 = match ? match.r2 : -1;
        if (match) { [dx, dy, dz] = match.dir; mag = 1; r2 = match.r2; peak = match.peak; }
        if (mag > 1e-6) {
          dx /= mag; dy /= mag; dz /= mag;
          if (dz < 0.15) { dz = 0.15; const m2 = Math.hypot(dx, dy, dz); dx /= m2; dy /= m2; dz /= m2; }
          const turn = Math.acos(clamp(dx * light.dir[0] + dy * light.dir[1] + dz * light.dir[2], -1, 1)) * 180 / Math.PI;
          const kd = TUNING.lightDirGlide && turn > TUNING.lightDirSnapDeg ? 1 : k;
          light.dir = [0, 1, 2].map((j) => light.dir[j] + kd * ([dx, dy, dz][j] - light.dir[j]));
          const dl = Math.hypot(light.dir[0], light.dir[1], light.dir[2]) || 1;
          light.dir = light.dir.map((v) => v / dl);
        }
        let conf = clamp((r2 - TUNING.lightConfR2[0]) / (TUNING.lightConfR2[1] - TUNING.lightConfR2[0]), 0, 1);
        if (TUNING.lightRobust) {
          conf = Math.max(conf, clamp((light.fitRel - TUNING.lightConfRel[0]) / (TUNING.lightConfRel[1] - TUNING.lightConfRel[0]), 0, 1));
        }
        light.dirConf += k * (conf - light.dirConf);
        const strength = clamp(peak / TUNING.skinRefLum, 0.3, 1.5);
        light.strength += k * (strength - light.strength);
      }
    }

    // Color: Gray World over background pixels (segmenter class 0), blown-out and dark pixels excluded.
    const lightDue = lightSegDue(now);
    const skinDue = wantSkinMask() && now - lastFoundSegAt > skinSegGap();
    // HUD 'light ms' = the light estimate itself; the segmentation call it may start has its own 'seg' figure.
    lightMs = performance.now() - t0;
    runSegmenter(now, lightDue, skinDue);
    postLightHint();
  }

  // ── WebGL renderer ───────────────────────────────────────────────────
  const PRECISION = [
    '#ifdef GL_FRAGMENT_PRECISION_HIGH',
    'precision highp float;',
    '#else',
    'precision mediump float;',
    '#endif',
  ].join(NL);

  const BG_VERT = [
    'attribute vec2 aPos;',
    'varying vec2 vUv;',
    'void main() { vUv = vec2(0.5 - aPos.x * 0.5, 0.5 - aPos.y * 0.5); gl_Position = vec4(aPos, 0.0, 1.0); }',
  ].join(NL);
  const BG_FRAG = [
    PRECISION,
    'varying vec2 vUv;',
    'uniform sampler2D uVideo;',
    'void main() { gl_FragColor = vec4(texture2D(uVideo, vUv).rgb, 1.0); }',
  ].join(NL);

  const MESH_VERT = [
    'attribute vec3 aPos; attribute vec2 aUv; attribute vec3 aNormal; attribute vec3 aLidM; attribute vec2 aSeg;',
    'varying vec2 vUv; varying vec3 vNormal; varying vec3 vLidM; varying vec2 vSeg;',
    'void main() { vUv = aUv; vNormal = aNormal; vLidM = aLidM; vSeg = aSeg; gl_Position = vec4(aPos, 1.0); }',
  ].join(NL);
  const MESH_FRAG = [
    PRECISION,
    'varying vec2 vUv; varying vec3 vNormal; varying vec3 vLidM; varying vec2 vSeg;',
    'uniform sampler2D uVideo; uniform sampler2D uMask; uniform vec2 uViewport; uniform float uSegWarp;',
    'uniform vec3 uLightColor; uniform vec3 uLightDir; uniform float uLightStrength; uniform float uLightConf; uniform float uExposure;',
    'uniform float uLightSH[9]; uniform float uLightModel;',
    'uniform float uLipMeanLum; uniform float uSkinMeanLum;',
    'uniform vec3 uLipAlbedo; uniform float uLipCov; uniform float uLipGlossCov; uniform float uLipSheenK; uniform float uLipRough; uniform float uLipSpec; uniform float uLipFlake; uniform float uLipOn;',
    'uniform vec3 uBlushAlbedo; uniform float uBlushCov;',
    // Blush from the face points (soft peach coral look): two rotated ellipses in the face's UV space, each
    // clipped to below the eye. Off (0) → the default baked blush mask.
    'uniform float uBlushDyn; uniform vec4 uBlushE0; uniform vec3 uBlushR0; uniform vec4 uBlushE1; uniform vec3 uBlushR1; uniform float uBlushInner;',
    'uniform vec4 uBlushNose; uniform float uBlushNoseA;',
    'uniform float uPearl;',
    'uniform vec3 uShadowAlbedo; uniform float uShadowCov; uniform float uShadowFlake; uniform float uShadowFlakeScale; uniform float uShadowFlakeDensity; uniform float uShadowSpec;',
    'uniform float uLidSparkle; uniform float uLidGlitter; uniform float uLidGrainRad; uniform float uLidMinGrainPx; uniform float uLidOpen; uniform float uLidGlitterPower; uniform float uLidGlitterGain; uniform float uLidGlitterBase;',
    'uniform float uLidShimmerBase; uniform float uLidSheen;',
    'uniform vec3 uShadow2Albedo; uniform float uShadow2Cov; uniform vec3 uInnerAlbedo; uniform float uInnerCov;',
    'uniform float uShadowZoned; uniform float uShadowLift; uniform float uShadowMetal; uniform float uShadowInnerSheer; uniform vec4 uShadowEye0; uniform vec4 uShadowEye1; uniform vec2 uShadowUp;',
    'uniform vec4 uPearlA; uniform vec4 uPearlB; uniform vec4 uPearlC; uniform vec4 uPearlD; uniform vec4 uLidAxis;',
    'uniform vec4 uVoroA; uniform vec4 uVoroB; uniform vec4 uVoroC; uniform float uVoroEdge; uniform vec4 uVoroD;',
    'uniform sampler2D uMask3; uniform vec4 uHlAreas; uniform float uHlLegacy; uniform vec3 uSkinColor;',
    'uniform vec4 uLipCenter; uniform float uCenterHalf; uniform float uCenterHl;',
    'uniform float uHlNat; uniform vec3 uHlLift; uniform vec3 uHlGloss; uniform vec2 uHlHead; uniform vec2 uHlRel; uniform vec2 uHlSkin; uniform float uHlSkinOn; uniform float uHlGlintScale; uniform float uHlGlintDensity;',
    'uniform sampler2D uMask2; uniform vec3 uHlAlbedo; uniform float uHlCov; uniform float uHlFlake; uniform vec3 uContourAlbedo; uniform float uContourCov; uniform vec2 uVolume; uniform float uVolLight;',
    // Default -> personalized shading: the previous mask (unit 8) mixed in for contourFadeMs. Absent on a device with < 9 texture units.
    '#ifdef XFADE',
    'uniform sampler2D uMask2Prev; uniform float uContourMix;',
    '#endif',
    'uniform vec3 uFoundAlbedo; uniform float uFoundCov; uniform float uFoundOpaque; uniform float uFoundShadeMax; uniform vec2 uFoundHair; uniform vec2 uFoundTone; uniform sampler2D uFoundSkin; uniform float uFoundSkinOn; uniform float uFoundFloor; uniform vec2 uFoundLowerV; uniform float uOccOn; uniform vec3 uOccGate; uniform vec3 uBrowAlbedo; uniform float uBrowCov; uniform float uBrowPowder; uniform float uBrowLift; uniform float uBrowSoft; uniform vec2 uBrowBang;',
    'uniform vec2 uBrowSkin[12]; uniform vec2 uBrowHead[2]; uniform vec2 uBrowTail[2]; uniform vec2 uBrowUp[2];',
    // Video look finish (0 = off, the product render is unchanged): soft-light blush, skin grade and spot evening, highlighter glow.
    'uniform float uBlushSoft; uniform vec3 uSkinTint; uniform float uSkinTone; uniform float uSkinClean; uniform float uHlGlow;',
    'uniform float uSkinWide;',
    'uniform vec2 uLookLip; uniform vec4 uLookLipLower;',
    // Video look (0 = off): skin tone evening by frequency separation, colour-blend blush and lip, local-contrast glow mask.
    'uniform float uSkinEven; uniform float uBlushColor; uniform float uLookLipColor; uniform float uLookToneMap;',
    'uniform vec3 uFaceRough; uniform float uFaceSheen; uniform float uEyeHole; uniform float uCap; uniform float uCapFade; uniform float uPowderTint; uniform vec2 uJawFloor; uniform float uContourDebug; uniform float uJawCap; uniform float uJawCullOn; uniform float uJawYaw;',
    'uniform sampler2D uEye; uniform sampler2D uBrowTex; uniform vec4 uEyeRect; uniform vec3 uLinerAlbedo; uniform float uLinerCov; uniform float uLinerAA; uniform float uLinerSoft; uniform vec3 uMascaraAlbedo; uniform float uMascaraCov; uniform float uEyeSoft; uniform float uLashBand; uniform float uLinerShade; uniform float uLashGloss; uniform float uBrowHairDepth; uniform float uBrowShift; uniform float uLashCore; uniform float uBrowHpx; uniform float uBrowSkinFloor; uniform float uBrowHairEdge; uniform float uBrowHeadSoft; uniform float uBrowTailFade; uniform float uBrowZoneSoft; uniform float uBrowFringeOn;',
    'uniform float uSpecMax; uniform float uFlakeDensity; uniform float uFlakeScale;',
    'uniform vec2 uTexel; uniform float uLipRed; uniform float uSkinRed; uniform float uRefine;',
    'uniform float uLipDetailGain; uniform float uLipGlint; uniform float uGlintThreshold;',
    'uniform float uDiffuseCap; uniform float uSkinRef;',
    'uniform float uSpecFill; uniform vec3 uLipColor; uniform float uPaperWhite; uniform float uRatioMax;',
    'uniform float uLipSpecMax; uniform vec2 uHlKeep;',
    'uniform float uLumGainMax; uniform float uCreaseCover;',
    'uniform vec3 uMatteSpec; uniform vec2 uDepthMatch; uniform vec2 uSeamPx; uniform float uLipOpacity; uniform float uLipOverlay;',
    'float lstar(float y) { return y > 0.008856 ? 116.0 * pow(y, 1.0 / 3.0) - 16.0 : 903.3 * y; }',
    'float ystar(float l) { return l > 8.0 ? pow((l + 16.0) / 116.0, 3.0) : l / 903.3; }',
    'uniform float uLipTranslucent; uniform float uMaskBias; uniform float uLipSheen;',
    'uniform sampler2D uOutline; uniform vec4 uOutlineRect; uniform float uOutlineSoft; uniform vec3 uLipFeather;',
    'uniform sampler2D uForm; uniform vec2 uFormStep; uniform float uFormTilt; uniform float uLowPx; uniform float uLipVolume; uniform float uFormOn; uniform vec2 uGlossMax; uniform vec2 uLightSize; uniform float uWideGloss; uniform vec3 uMouthN; uniform float uGlossGain; uniform float uFrontGloss; uniform float uGlossFlat; uniform vec4 uGlossShape; uniform vec3 uGlossTone; uniform vec4 uEnvGloss; uniform float uGlossRough; uniform float uGlossKnee; uniform float uSharpW;',
    'uniform float uHlLocal; uniform vec2 uHlSat; uniform float uHlBlown; uniform float uOpaqueShadeGamma; uniform float uLipFill;',
    'uniform float uGlossScale; uniform float uRimTilt;',
    'uniform float uLipDetail; uniform vec2 uDetailNoise; uniform float uHlSparkle; uniform float uWideDetail; uniform float uGlossAniso; uniform float uGlossCavity;',
    'uniform vec2 uInner[20]; uniform float uTeethReach; uniform vec2 uTeethRed; uniform vec2 uTeethBright; uniform vec2 uTeethFirm; uniform float uTeethOn; uniform float uMouthOpen;',
    'uniform float uTeethGuard; uniform vec2 uTeethSat; uniform float uTeethDark;',
    // x: 1 inside the drawn inner lip ring; y: 1 inside or near it, fading to 0 at uTeethReach px outside (video px).
    'vec2 mouthZone(vec2 p) {',
    '  float d = 1e9; bool inside = false;',
    '  for (int i = 0; i < 20; i++) {',
    '    vec2 a = uInner[i]; vec2 b = i < 19 ? uInner[i + 1] : uInner[0];',
    '    vec2 ab = b - a; float t = clamp(dot(p - a, ab) / max(dot(ab, ab), 1e-4), 0.0, 1.0);',
    '    d = min(d, length(p - a - ab * t));',
    '    if ((a.y > p.y) != (b.y > p.y) && p.x < (b.x - a.x) * (p.y - a.y) / (b.y - a.y) + a.x) inside = !inside;',
    '  }',
    '  return inside ? vec2(1.0) : vec2(0.0, 1.0 - smoothstep(0.5 * uTeethReach, uTeethReach, d));',
    '}',
    'float redness(vec3 c) { return (c.r - c.g) / (c.r + c.g + c.b + 1e-4); }',
    // Screen-space lip outline (video coordinates): r = paint area, g = lip form; 0 outside.
    'vec2 outline2(vec2 s) {',
    '  vec2 p = (s - uOutlineRect.xy) / uOutlineRect.zw;',
    '  return (p.x < 0.0 || p.y < 0.0 || p.x > 1.0 || p.y > 1.0) ? vec2(0.0) : texture2D(uOutline, p).rg;',
    '}',
    'float outlineAt(vec2 s) { return outline2(s).r; }',
    // The unexpanded landmark outline (B): inside it the lip, between it and the overlip ring the skin.
    'float baseOutlineAt(vec2 s) {',
    '  vec2 p = (s - uOutlineRect.xy) / uOutlineRect.zw;',
    '  return (p.x < 0.0 || p.y < 0.0 || p.x > 1.0 || p.y > 1.0) ? 0.0 : texture2D(uOutline, p).b;',
    '}',
    // Outer-edge kernel (TUNING.lipEdgeInset): 9 taps at the radius (centre 4, sides 2, diagonals 1) blended with 4 taps at half of it
    // (weight uLipFeather.z), then remapped smoothstep(uLipFeather.x, uLipFeather.y) so the soft ramp lies mostly inside the lip line.
    'float edgeRemap(float a) { return uLipFeather.x > 0.0 ? smoothstep(uLipFeather.x, uLipFeather.y, a) : a; }',
    // 11-15: 16 taps in two rings that are turned 22.5 degrees against each other (no gap along a diagonal edge, which the 13 taps left
    // as lumps at a wide radius): centre 4, 8 taps at half the radius weight 2.5 x uLipFeather.z, 8 taps at the radius weight 1.
    // uLipFeather.z = 0 drops the half ring. The same kernel serves the paint edge and the overlip test (baseSel).
    'float outSel(vec2 s, bool baseSel) { return baseSel ? baseOutlineAt(s) : outlineAt(s); }',
    'float edgeKernel(vec2 s, vec2 so, bool baseSel) {',
    '  vec2 sd = so * 0.7071;',
    '  float a = 4.0 * outSel(s, baseSel) + outSel(s + vec2(so.x, 0.0), baseSel) + outSel(s - vec2(so.x, 0.0), baseSel) + outSel(s + vec2(0.0, so.y), baseSel) + outSel(s - vec2(0.0, so.y), baseSel)',
    '    + outSel(s + sd, baseSel) + outSel(s - sd, baseSel) + outSel(s + vec2(sd.x, -sd.y), baseSel) + outSel(s + vec2(-sd.x, sd.y), baseSel);',
    '  float w = 12.0;',
    '  if (uLipFeather.z > 0.0) {',
    '    vec2 h = so * 0.5; vec2 hp = h * vec2(0.9239, 0.3827); vec2 hq = h * vec2(0.3827, 0.9239);',
    '    float ring = outSel(s + hp, baseSel) + outSel(s - hp, baseSel) + outSel(s + vec2(hp.x, -hp.y), baseSel) + outSel(s + vec2(-hp.x, hp.y), baseSel)',
    '      + outSel(s + hq, baseSel) + outSel(s - hq, baseSel) + outSel(s + vec2(hq.x, -hq.y), baseSel) + outSel(s + vec2(-hq.x, hq.y), baseSel);',
    '    float wh = 2.5 * uLipFeather.z;',
    '    a += wh * ring; w += 8.0 * wh;',
    '  }',
    '  return edgeRemap(a / w);',
    '}',
    'float edgeSoft(vec2 s, vec2 so) { return edgeKernel(s, so, false); }',
    'float edgeSoftBase(vec2 s, vec2 so) { return edgeKernel(s, so, true); }',
    // Screen-space eye canvas (video coordinates): r = eyeliner, g = mascara, b = inner-corner pearl, a = brow.
    'vec4 eyeAt(vec2 s) {',
    '  vec2 p = (s - uEyeRect.xy) / uEyeRect.zw;',
    '  return (p.x < 0.0 || p.y < 0.0 || p.x > 1.0 || p.y > 1.0) ? vec4(0.0) : texture2D(uEye, p);',
    '}',
    // Brow paint: its own canvas (green), same rectangle as the eye canvas.
    'float lashGlintAt(vec2 s) {',
    '  vec2 p = (s - uEyeRect.xy) / uEyeRect.zw;',
    '  return (p.x < 0.0 || p.y < 0.0 || p.x > 1.0 || p.y > 1.0) ? 0.0 : texture2D(uBrowTex, p).r;',
    '}',
    'float browZoneAt(vec2 s) {',
    '  vec2 p = (s - uEyeRect.xy) / uEyeRect.zw;',
    '  return (p.x < 0.0 || p.y < 0.0 || p.x > 1.0 || p.y > 1.0) ? 0.0 : texture2D(uBrowTex, p).b;',
    '}',
    'float browAt(vec2 s) {',
    '  vec2 p = (s - uEyeRect.xy) / uEyeRect.zw;',
    '  return (p.x < 0.0 || p.y < 0.0 || p.x > 1.0 || p.y > 1.0) ? 0.0 : texture2D(uBrowTex, p).g;',
    '}',
    'float formAt(vec2 s) {',
    '  vec2 p = (s - uOutlineRect.xy) / uOutlineRect.zw;',
    '  return (p.x < 0.0 || p.y < 0.0 || p.x > 1.0 || p.y > 1.0) ? 0.0 : texture2D(uForm, p).r;',
    '}',
    'vec3 toLin(vec3 c) { return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c)); }',
    'vec3 toSrgb(vec3 c) { c = clamp(c, 0.0, 1.0); return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, c)); }',
    'float lum(vec3 c) { return dot(c, vec3(0.2126, 0.7152, 0.0722)); }',
    'float hash(vec2 p) { return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453); }',
    // GGX (Trowbridge-Reitz) with Smith-Schlick geometry and Schlick Fresnel, F0 = 0.04.
    'float ggx(vec3 n, vec3 l, vec3 v, float rough) {',
    '  vec3 h = normalize(l + v);',
    '  float nh = max(dot(n, h), 0.0); float nl = max(dot(n, l), 0.0); float nv = max(dot(n, v), 1e-3);',
    // Clamp a2 and the denominator so mediump GPUs never underflow to 0 (D = inf → NaN pixels).
    '  float a = rough * rough; float a2 = max(a * a, 1e-3);',
    '  float d = nh * nh * (a2 - 1.0) + 1.0;',
    '  float D = a2 / (3.14159 * max(d * d, 1e-4));',
    '  float k = (rough + 1.0) * (rough + 1.0) / 8.0;',
    '  float G = (nl / (nl * (1.0 - k) + k)) * (nv / (nv * (1.0 - k) + k));',
    '  float F = 0.04 + 0.96 * pow(1.0 - max(dot(h, v), 0.0), 5.0);',
    '  return D * G * F / (4.0 * nv);',
    '}',
    // Peak-normalized GGX lobe (1 where the normal faces the half vector).
    'float lobeN(float nh, float r) { float a2 = max(r * r * r * r, 1e-4); float q = a2 / (nh * nh * (a2 - 1.0) + 1.0); return q * q; }',
    // SH9 irradiance at n. The Lambert band factors Â_l (π, 2π/3, π/4) are already in the coefficients (lambertToSH).
    'float shE(vec3 n) {',
    '  return 0.282095 * uLightSH[0] + 0.488603 * (uLightSH[1] * n.y + uLightSH[2] * n.z + uLightSH[3] * n.x)',
    '    + 1.092548 * (uLightSH[4] * n.x * n.y + uLightSH[5] * n.y * n.z + uLightSH[7] * n.x * n.z)',
    '    + 0.315392 * uLightSH[6] * (3.0 * n.z * n.z - 1.0) + 0.546274 * uLightSH[8] * (n.x * n.x - n.y * n.y);',
    '}',
    // lobeN with roughness r(1 + k) along the tangent t and r / (1 + k) across it (peak 1, same as lobeN at k = 0).
    'float lobeA(vec3 nn, vec3 t, vec3 h, float r, float k) {',
    '  float a = max(r * r, 1e-2);',
    '  vec3 tt = normalize(t - nn * dot(nn, t)); vec3 bb = cross(nn, tt);',
    '  float hx = dot(h, tt) / (a * (1.0 + k)), hy = dot(h, bb) * (1.0 + k) / a, hz = dot(h, nn);',
    '  float q = 1.0 / max(hx * hx + hy * hy + hz * hz, 1e-4);',
    '  return hz > 0.0 ? q * q : 0.0;',
    '}',
    // Flakes are fixed to UV cells so they stay on the face when the head turns.
    'float flake(vec2 uv, vec3 n, vec3 l, vec3 v) {',
    '  vec2 cell = floor(uv * uFlakeScale);',
    '  if (hash(cell) < uFlakeDensity) return 0.0;',
    '  vec3 jitter = vec3(hash(cell + 1.3), hash(cell + 7.1), hash(cell + 3.7)) - 0.5;',
    '  vec3 fn = normalize(n + jitter * 0.9);',
    '  return pow(max(dot(fn, normalize(l + v)), 0.0), 60.0);',
    '}',
    // Density is the pearl share (0.2 = 20% of cells). Shimmer: silk grains. Glitter: small ellipses.
    'float lidGrain(vec2 uv) {',
    '  if (uShadowFlakeDensity < 0.001) return 0.0;',
    '  vec2 g = uv * uShadowFlakeScale;',
    '  vec2 cell = floor(g);',
    '  if (hash(cell) >= uShadowFlakeDensity) return 0.0;',
    '  vec2 f = fract(g) - 0.5;',
    '  vec2 stretch = vec2(1.0 + 0.4 * (hash(cell + 5.1) - 0.5), 1.0 + 0.4 * (hash(cell + 6.3) - 0.5));',
    '  float rad = 0.16;',
    '  float d = 1.0 - smoothstep(rad * 0.15, rad, length(f * stretch));',
    '  return d * (0.55 + 0.45 * hash(cell + 4.1));',
    '}',
    'float lidFlake(vec2 uv, vec3 n, vec3 l, vec3 v) {',
    '  float grain = lidGrain(uv);',
    '  if (grain < 0.001) return 0.0;',
    '  vec2 cell = floor(uv * uShadowFlakeScale);',
    '  vec3 jitter = vec3(hash(cell + 1.3), hash(cell + 7.1), hash(cell + 3.7)) - 0.5;',
    '  vec3 fn = normalize(n + jitter * 0.9);',
    '  float ndh = max(dot(fn, normalize(l + v)), 0.0);',
    '  return grain * pow(ndh, 6.0);',
    '}',
    // TUNING.lidSparkle: one grain per cell at a random spot, round on screen, radius never under lidMinGrainPx.
    'float lidGrain2(vec2 uv) {',
    '  if (uShadowFlakeDensity < 0.001) return 0.0;',
    '  vec2 g = uv * uShadowFlakeScale;',
    '  vec2 cell = floor(g);',
    '  if (hash(cell) >= uShadowFlakeDensity) return 0.0;',
    // vLidM: px^2 per cell^2 here, split into the cell size in pixels and a unit-area shape.
    '  vec3 Mc = vLidM;',
    '  float area = sqrt(max(Mc.x * Mc.z - Mc.y * Mc.y, 1e-6));',
    '  float px = max(sqrt(area), 1.0);',
    '  vec3 M = Mc / area;',
    '  vec2 ext = sqrt(max(M.zx, 0.05));',
    '  float rad = min(max(uLidGrainRad, uLidMinGrainPx / px), 0.45 / max(ext.x, ext.y));',
    '  vec2 c = (vec2(hash(cell + 8.3), hash(cell + 9.7)) - 0.5) * max(1.0 - 2.0 * rad * ext, 0.0);',
    '  vec2 f = (fract(g) - 0.5 - c) * vec2(1.0 + 0.4 * (hash(cell + 5.1) - 0.5), 1.0 + 0.4 * (hash(cell + 6.3) - 0.5));',
    '  float r = sqrt(max(f.x * f.x * M.x + 2.0 * f.x * f.y * M.y + f.y * f.y * M.z, 0.0));',
    '  float aa = 0.6 / px;',
    '  float d = 1.0 - smoothstep(rad - aa, rad + aa, r);',
    '  return d * (0.55 + 0.45 * hash(cell + 4.1));',
    '}',
    'vec3 lidFacet(vec2 uv, vec3 n, float spread) {',
    '  vec2 cell = floor(uv * uShadowFlakeScale);',
    '  vec3 jitter = vec3(hash(cell + 1.3), hash(cell + 7.1), hash(cell + 3.7)) - 0.5;',
    '  return normalize(n + jitter * spread);',
    '}',
    'float lidShimmer2(float grain, vec2 uv, vec3 n, vec3 l, vec3 v) {',
    '  if (grain < 0.001) return 0.0;',
    '  return grain * pow(max(dot(lidFacet(uv, n, 0.9), normalize(l + v)), 0.0), 6.0);',
    '}',
    // Glitter flashes toward a fixed light above the camera, so they follow the head, not the 0.5 s light estimate.
    'float lidGlint(float grain, vec2 uv, vec3 n, vec3 v) {',
    '  if (grain < 0.001) return 0.0;',
    '  vec3 h = normalize(normalize(vec3(0.0, 0.35, 1.0)) + v);',
    '  return grain * pow(max(dot(lidFacet(uv, n, 1.2), h), 0.0), uLidGlitterPower);',
    '}',
    // Cell-unit vector -> unit-area screen-shaped vector (vLidM metric), so lid grains are round on screen.
    'vec2 lidScreenVec(vec2 f, vec3 M) {',
    '  float a = sqrt(max(M.x, 1e-4));',
    '  return vec2(a * f.x + M.y / a * f.y, sqrt(max(M.z - M.y * M.y / max(M.x, 1e-4), 1e-4)) * f.y);',
    '}',
    // 11-17 v6: two hash values from one sin (Voronoi feature-point jitter, the cheaper hash for the 9-cell search).
    'vec2 hash22(vec2 p) { return fract(sin(vec2(dot(p, vec2(127.1, 311.7)), dot(p, vec2(269.5, 183.3)))) * 43758.5453); }',
    // Each eye's corner axis on screen (JS, per frame), so a facet tilt is built in the lid's own tangent frame and turns
    // with the face (11-17 v4: the tilt used to be added on the screen x / y, a pattern fixed to the screen).
    'vec2 lidAxisAt(vec2 uv) {',
    '  bool first = abs(uv.x - 0.5 * (uShadowEye0.x + uShadowEye0.z)) < abs(uv.x - 0.5 * (uShadowEye1.x + uShadowEye1.z));',
    '  return first ? uLidAxis.xy : uLidAxis.zw;',
    '}',
    // One Voronoi octave on the lid at grid frequency freq: feature points jitter in their cells (fixed by the cell hash),
    // each with a random additive weight (uVoroC.z, random sizes). Distances use the screen metric (vLidM), so cells are
    // not stretched by the atlas. Returns (F1, F2, vector from the pixel to the winning point); cw = winning cell,
    // px = cell size in pixels.
    'vec4 voroOctave(vec2 uv, float freq, float seed, out vec2 cw, out float px) {',
    '  vec2 g = uv * freq;',
    '  vec2 ci = floor(g); vec2 f = g - ci;',
    '  float kk = freq / uShadowFlakeScale;',
    '  vec3 Mc = vLidM / (kk * kk);',
    '  float area = sqrt(max(Mc.x * Mc.z - Mc.y * Mc.y, 1e-6));',
    '  px = max(sqrt(area), 1e-3);',
    '  vec3 M = Mc / area;',
    '  float d1 = 1e3; float d2 = 1e3; vec2 v1 = vec2(0.0); cw = vec2(0.0);',
    '  for (int j = -1; j <= 1; j++) {',
    '    for (int i = -1; i <= 1; i++) {',
    '      vec2 o = vec2(float(i), float(j)); vec2 cc = ci + o + seed;',
    '      vec2 jt = hash22(cc);',
    '      vec2 q = lidScreenVec(o + 0.05 + 0.9 * jt - f, M);',
    '      float d = length(q) - uVoroC.z * fract(jt.x * 7.13 + jt.y * 3.71);',
    '      if (d < d1) { d2 = d1; d1 = d; cw = cc; v1 = q; } else if (d < d2) { d2 = d; }',
    '    }',
    '  }',
    '  return vec4(d1, d2, v1);',
    '}',
    // 11-17 v6 product pearl (shimmer / metallic / glitter; uVoroA..C from SHADOW_VORO and the app sliders). Octave 0 at
    // the finish's grain scale, then up to two finer octaves (x2 each) as detail allows, weighted rough^n. A grain is a
    // round dot at its cell point (fill 0) or the whole cell up to a gap (fill 1). Its flat facet tilts in the lid's
    // tangent frame and is domed, so one side catches more light; the flash narrows as the roughness drops. An octave
    // whose cells get under ~2 px fades out (no shimmering noise). xyz = flash light, w = grain body.
    'vec4 lidVoroPearl(vec2 uv, vec3 nm, vec3 T, vec3 B, vec3 h) {',
    '  vec4 acc = vec4(0.0);',
    '  float rough = uVoroA.z;',
    '  float sharp = uVoroB.z * mix(1.0, 0.25, rough);',
    '  float base = uShadowFlakeScale * uVoroA.x;',
    '  for (int o = 0; o < 3; o++) {',
    '    float fo = float(o);',
    '    float w = o == 0 ? 1.0 : pow(mix(0.5, 1.0, rough), fo) * clamp(uVoroA.y - fo + 1.0, 0.0, 1.0);',
    '    if (w < 0.01) break;',
    '    vec2 cw; float px;',
    '    vec4 vo = voroOctave(uv, base * pow(2.0, fo), 31.0 * fo, cw, px);',
    '    w *= smoothstep(1.3, 2.6, px);',
    '    if (hash(cw + 0.7) >= uVoroA.w || w < 0.01) continue;',
    '    float aa = uVoroEdge / px;',
    '    float rD = uVoroC.w * mix(0.6, 1.3, hash(cw + 2.9));',
    '    float br = mix(0.45, 1.0, hash(cw + 4.1));',
    '    vec2 tl = hash22(cw + 1.3) - 0.5;',
    '    vec3 fc = normalize(nm + (tl.x * T + tl.y * B) * 1.3);',
    // Iridescent sparkle: a thin-film colour per flake (its own thickness) whose phase moves with the viewing angle.
    '    float cv = max(dot(fc, vec3(0.0, 0.0, 1.0)), 0.2);',
    '    vec3 film = 0.55 + 0.45 * cos(6.2832 * (1.5 * hash(cw + 5.7) + 0.9 / cv + vec3(0.0, 0.33, 0.67)));',
    '    vec3 hue = mix(vec3(1.0), film, uVoroB.w);',
    // Glint sparkle (CG star): a flake facing the half vector throws a thin 4-ray star along the screen axes (like a
    // camera star filter), inside its cell, only while it flashes hard.
    '    if (o == 0 && uVoroD.y > 0.001) {',
    '      float fl = pow(max(dot(fc, h), 0.0), sharp);',
    '      float sw = max(0.05, 1.0 / px);',
    '      vec2 q = vo.zw;',
    '      float st = exp(-abs(q.y) / sw) * exp(-abs(q.x) * 3.0) + exp(-abs(q.x) / sw) * exp(-abs(q.y) * 3.0);',
    '      acc.rgb += hue * (uVoroD.y * 0.6 * st * smoothstep(0.5, 0.95, fl) * br * w);',
    '    }',
    '    float cov = w * mix(1.0 - smoothstep(rD - aa, rD + aa, length(vo.zw)), smoothstep(uVoroB.y - aa, uVoroB.y + aa, 0.5 * (vo.y - vo.x)), uVoroB.x);',
    '    if (cov < 0.001) continue;',
    '    vec2 loc = -vo.zw / max(mix(rD, 0.45, uVoroB.x), 0.05);',
    '    vec3 fd = normalize(fc + 0.45 * (loc.x * T + loc.y * B));',
    '    float ndh = max(dot(fd, h), 0.0);',
    // A rough grain spreads its flash wider, so it is dimmer per pixel (the light it returns stays about the same).
    '    float flash = (pow(ndh, sharp * mix(0.6, 1.4, br)) + 0.3 * pow(ndh, 6.0)) * mix(1.0, 0.6, rough);',
    '    float body = clamp(ndh / max(dot(fc, h), 0.05), 0.6, 1.4);',
    '    acc += vec4(hue * (cov * br * flash), cov * br * body);',
    '  }',
    '  return acc;',
    '}',
    // 11-17 v7 Micro shimmer: the fine dust under glitter (reference: dense tiny glints between the flakes). One dot per
    // cell at 2.6x the grain frequency, capped at 4x the base (v8: the finer glitter keeps a visible dust; others as v7), own cell only (no neighbour search), soft wide glint, faded under ~1 px.
    'vec4 lidMicroDust(vec2 uv, vec3 nm, vec3 T, vec3 B, vec3 h) {',
    '  float kk = min(uVoroA.x * 2.6, 4.0);',
    '  vec2 g = uv * uShadowFlakeScale * kk;',
    '  vec2 ci = floor(g); vec2 jt = hash22(ci + 211.0);',
    '  vec3 Mc = vLidM / (kk * kk);',
    '  float area = sqrt(max(Mc.x * Mc.z - Mc.y * Mc.y, 1e-6));',
    '  float px = max(sqrt(area), 1e-3);',
    '  vec2 q = lidScreenVec(g - ci - (0.15 + 0.7 * jt), Mc / area);',
    '  float aa = 0.7 / px;',
    '  float cov = (1.0 - smoothstep(0.22 - aa, 0.22 + aa, length(q))) * smoothstep(1.0, 2.0, px) * step(hash(ci + 3.1), 0.7);',
    '  if (cov < 0.001) return vec4(0.0);',
    '  float ndh = max(dot(normalize(nm + ((jt.x - 0.5) * T + (jt.y - 0.5) * B) * 1.1), h), 0.0);',
    '  return vec4(vec3(cov * (pow(ndh, 14.0) + 0.25 * pow(ndh, 4.0))), 0.5 * cov);',
    '}',
    // 11-17 v7 sequin flakes (product names like spangle / parts / chunky): sparse flat hexagons at 0.45x the grain
    // frequency, turned at random, a sharp flash and a strong thin-film colour.
    'vec4 lidHexFlake(vec2 uv, vec3 nm, vec3 T, vec3 B, vec3 h) {',
    '  vec2 cw; float px;',
    '  vec4 vo = voroOctave(uv, uShadowFlakeScale * uVoroA.x * 0.45, 77.0, cw, px);',
    '  if (hash(cw + 0.7) >= 0.25) return vec4(0.0);',
    '  float an = 6.2832 * hash(cw + 6.3);',
    '  vec2 r = mat2(cos(an), sin(an), -sin(an), cos(an)) * vo.zw;',
    '  vec2 a = abs(r);',
    '  float d = max(a.x * 0.866 + a.y * 0.5, a.y);',
    '  float rad = 0.36 * mix(0.8, 1.2, hash(cw + 2.9));',
    '  float aa = 0.6 / px;',
    '  float cov = (1.0 - smoothstep(rad - aa, rad + aa, d)) * smoothstep(1.5, 3.0, px);',
    '  if (cov < 0.001) return vec4(0.0);',
    '  vec2 tl = hash22(cw + 1.3) - 0.5;',
    '  vec3 fc = normalize(nm + (tl.x * T + tl.y * B) * 1.4);',
    '  float ndh = max(dot(fc, h), 0.0);',
    '  vec3 film = 0.55 + 0.45 * cos(6.2832 * (1.5 * hash(cw + 5.7) + 0.9 / max(fc.z, 0.2) + vec3(0.0, 0.33, 0.67)));',
    '  vec3 hue = mix(vec3(1.0), film, max(uVoroB.w, 0.5));',
    '  return vec4(hue * cov * (pow(ndh, 80.0) * 1.1 + 0.3 * pow(ndh, 6.0)), cov * 0.9);',
    '}',
    // W3C overlay (the base decides): a 0.5 grey blend leaves the base as it is.
    'vec3 overlayB(vec3 b, vec3 s) {',
    '  return mix(2.0 * b * s, vec3(1.0) - 2.0 * (vec3(1.0) - b) * (vec3(1.0) - s), step(vec3(0.5), b));',
    '}',
    // Lid relief from the camera itself (no wrinkle detection): brightness read as height. xy = screen gradient of the
    // brightness ratio (r px), z = brightness against a wider ring (3r): > 1 on the lit fold, < 1 inside a crease.
    'vec3 lidRelief(vec2 s, float camL) {',
    '  vec2 tx = vec2(uTexel.x * uPearlC.y, 0.0); vec2 ty = vec2(0.0, uTexel.y * uPearlC.y);',
    '  float lr = lum(toLin(texture2D(uVideo, s - tx).rgb)); float ll = lum(toLin(texture2D(uVideo, s + tx).rgb));',
    '  float lu = lum(toLin(texture2D(uVideo, s - ty).rgb)); float ld = lum(toLin(texture2D(uVideo, s + ty).rgb));',
    '  vec2 w = 3.0 * (tx + ty);',
    '  float wide = 0.5 * (lum(toLin(texture2D(uVideo, s + w).rgb)) + lum(toLin(texture2D(uVideo, s - w).rgb)));',
    '  float mean = max(0.25 * (lr + ll + lu + ld), 1e-3);',
    '  return vec3(0.5 * (lr - ll) / mean, 0.5 * (lu - ld) / mean, camL / max(0.5 * (wide + mean), 1e-3));',
    '}',
    'float shadowSheen(vec3 n, vec3 l, vec3 v, float rough) {',
    '  if (rough > 0.97) return 0.0;',
    '  float r = max(rough, 0.05);',
    '  float lobe = max(lobeN(max(dot(n, normalize(l + v)), 0.0), r), 0.55 * lobeN(max(dot(n, normalize(vec3(0.0, 0.3, 1.0) + v)), 0.0), r));',
    '  float sm = 1.0 - rough;',
    '  return lobe * sm * sm * uFaceSheen * uSkinMeanLum * 2.4;',
    '}',
    // Shimmer pearls peak above the pupil (mid lid) and fall off toward the crease and the lash line.
    'float lidPearlFade(float maskB) {',
    '  float t = clamp((maskB - 0.4) / 0.6, 0.0, 1.0);',
    '  float d = (t - 0.62) / 0.32;',
    '  return exp(-d * d);',
    '}',
    // Powder sheen (blush, shadow, highlighter): broad GGX lobe on the mesh normal, key light or the
    // always-present frontal source, peak by smoothness and scene brightness. Matte ≈ 0.
    'float powderSheen(vec3 n, vec3 l, vec3 v, float rough) {',
    '  float r = sqrt(rough * rough + 0.2);',
    '  float lobe = max(lobeN(max(dot(n, normalize(l + v)), 0.0), r), 0.6 * lobeN(max(dot(n, normalize(vec3(0.0, 0.3, 1.0) + v)), 0.0), r));',
    '  float sm = 1.0 - rough;',
    '  return lobe * sm * sm * sm * uFaceSheen * uSkinMeanLum * 3.0;',
    '}',
    // Product albedo under the current light, shaded by the real camera brightness relative to the zone mean.
    'vec3 layer(vec3 cam, vec3 albedo, float refLum, float shadeMax) {',
    '  float shade = clamp(lum(cam) / max(refLum, 1e-3), 0.0, shadeMax);',
    '  return albedo * uLightColor * shade * uExposure;',
    '}',
    // Translucent powder: the camera skin filtered by the pigment (thin film), so a light shade on deep
    // skin tints it instead of laying an ashy patch over it (LaPa 10-25).
    'vec3 powder(vec3 cam, vec3 albedo) {',
    '  vec3 tint = cam * sqrt(clamp(albedo / uPaperWhite, 0.0, 1.0));',
    '  return mix(layer(cam, albedo, uSkinMeanLum, 1.6), tint, uPowderTint);',
    '}',
    // 11-17 product shadow: one pass of pigment over c. Darker than the lid: a multiply film (skin texture stays).
    // Lighter than the lid (pastel, champagne): part of it becomes powder, so the lid can actually get lighter.
    'vec3 shadowPack(vec3 c, vec3 cam, vec3 alb) {',
    '  vec3 pw = powder(cam, alb);',
    '  float lift = uShadowLift * clamp(3.0 * (lum(pw) - lum(cam)) / max(lum(cam), 1e-3), 0.0, 1.0);',
    '  return mix(c * clamp(alb / max(uPaperWhite, 1e-3), 0.0, 1.0), pw, lift);',
    '}',
    // Position along the eye from the inner corner (0) to the outer corner (1); the atlas corners are constants.
    // y: distance above the corner-to-corner line in eye widths (positive = lid side, uShadowUp gives the sign per eye).
    'vec2 shadowSpan(vec2 uv) {',
    '  bool first = abs(uv.x - 0.5 * (uShadowEye0.x + uShadowEye0.z)) < abs(uv.x - 0.5 * (uShadowEye1.x + uShadowEye1.z));',
    '  vec4 e = first ? uShadowEye0 : uShadowEye1;',
    '  vec2 d = e.zw - e.xy; vec2 q = uv - e.xy; float dd = max(dot(d, d), 1e-8);',
    '  return vec2(dot(q, d) / dd, (first ? uShadowUp.x : uShadowUp.y) * (d.x * q.y - d.y * q.x) / dd);',
    '}',
    // W3C soft light on sRGB-encoded values: the base keeps its light and shade, the blend colour tints it.
    'vec3 softLight(vec3 b, vec3 s) {',
    '  vec3 d = mix(sqrt(b), ((16.0 * b - 12.0) * b + 4.0) * b, step(b, vec3(0.25)));',
    '  return mix(b + (2.0 * s - 1.0) * (d - b), b - (1.0 - 2.0 * s) * b * (1.0 - b), step(s, vec3(0.5)));',
    '}',
    // Video look only: pull the skin toward its 8-sample ring mean, fully on small darker spots (blemishes, freckles),
    // partly elsewhere; hair and lashes (much darker than the ring) are left alone.
    'vec3 skinClean(vec3 c, vec2 p) {',
    '  vec3 s = vec3(0.0);',
    '  for (int i = 0; i < 8; i++) {',
    '    float a = float(i) * 0.785398;',
    '    s += toLin(texture2D(uVideo, p + vec2(cos(a), sin(a)) * uTexel * (mod(float(i), 2.0) < 0.5 ? 5.0 : 10.0)).rgb);',
    '  }',
    '  vec3 m = s / 8.0;',
    '  float r = lum(c) / max(lum(m), 1e-4);',
    '  float spot = (1.0 - smoothstep(0.85, 0.98, r)) * smoothstep(0.5, 0.7, r);',
    '  return mix(c, m, mix(0.35, 1.0, spot) * smoothstep(0.45, 0.6, r));',
    '}',
    // Wide blemishes only: reject non-skin neighbours, retain fine detail elsewhere. 8 extra reads only in the look branch.
    'vec3 skinCleanWide(vec3 c, vec2 p) {',
    '  vec3 s = vec3(0.0); float weight = 0.0;',
    '  vec3 skin = uSkinColor / max(lum(uSkinColor), 1e-4);',
    '  for (int i = 0; i < 8; i++) {',
    '    float a = float(i) * 0.785398 + 0.392699;',
    '    float radius = (mod(float(i), 2.0) < 0.5 ? 14.0 : 24.0) * uViewport.y / 720.0;',
    '    vec3 q = toLin(texture2D(uVideo, p + vec2(cos(a), sin(a)) * uTexel * radius).rgb);',
    '    float w = (1.0 - smoothstep(0.18, 0.48, length(q / max(lum(q), 1e-4) - skin))) * smoothstep(0.35, 0.65, lum(q) / max(uSkinMeanLum, 1e-4));',
    '    s += q * w; weight += w;',
    '  }',
    '  vec3 m = weight > 0.1 ? s / weight : c;',
    '  float r = lum(c) / max(lum(m), 1e-4);',
    '  float redSpot = max(0.0, c.r / max(c.g, 1e-4) - m.r / max(m.g, 1e-4));',
    '  float spot = max(1.0 - smoothstep(0.84, 0.99, r), smoothstep(0.05, 0.24, redSpot));',
    '  return mix(c, m, 0.75 * spot * smoothstep(0.35, 0.6, r));',
    '}',
    // Video look only: low-pass skin (wide ring, non-skin neighbours rejected). Frequency separation: the caller moves this
    // low band toward an even tone and adds the pixel's own fine detail (pores, hair, creases) back unchanged.
    'vec3 skinLowPass(vec3 c, vec2 p) {',
    '  vec3 s = c; float weight = 1.0;',
    '  vec3 skin = uSkinColor / max(lum(uSkinColor), 1e-4);',
    '  for (int i = 0; i < 8; i++) {',
    '    float a = float(i) * 0.785398 + 0.392699;',
    '    float radius = (mod(float(i), 2.0) < 0.5 ? 12.0 : 22.0) * uViewport.y / 720.0;',
    '    vec3 q = toLin(texture2D(uVideo, p + vec2(cos(a), sin(a)) * uTexel * radius).rgb);',
    '    float w = (1.0 - smoothstep(0.15, 0.4, length(q / max(lum(q), 1e-4) - skin))) * smoothstep(0.4, 0.7, lum(q) / max(uSkinMeanLum, 1e-4));',
    '    s += q * w; weight += w;',
    '  }',
    '  return s / weight;',
    '}',
    // Video look only: a raised, lit point (brighter than its 4 neighbours and than the face mean) gets the glow; pores,
    // creases and shaded skin do not. The local-contrast specular mask the lip gloss already uses (uGlossCavity).
    'float glowMask(vec2 p, float l) {',
    '  float r = 6.0 * uViewport.y / 720.0;',
    '  float m = 0.25 * (lum(toLin(texture2D(uVideo, p + vec2(r, 0.0) * uTexel).rgb)) + lum(toLin(texture2D(uVideo, p - vec2(r, 0.0) * uTexel).rgb))',
    '    + lum(toLin(texture2D(uVideo, p + vec2(0.0, r) * uTexel).rgb)) + lum(toLin(texture2D(uVideo, p - vec2(0.0, r) * uTexel).rgb)));',
    '  return smoothstep(0.97, 1.06, l / max(m, 1e-4)) * smoothstep(0.8, 1.1, l / max(uSkinMeanLum, 1e-4));',
    '}',
    'vec3 hardLight(vec3 base, vec3 blend) {',
    '  vec3 lo = 2.0 * base * blend;',
    '  vec3 hi = vec3(1.0) - 2.0 * (vec3(1.0) - base) * (vec3(1.0) - blend);',
    '  return mix(lo, hi, step(vec3(0.5), blend));',
    '}',
    // One cheek: uv offset from the centre rotated into the ellipse's axes (r.x = cos, r.y = sin of the cheek's
    // tilt), falloff from the soft inner radius (uBlushInner) to the rim, and only below the lower lid (r.z, UV y points up).
    'float blushEll(vec2 uv, vec4 e, vec3 r) {',
    '  vec2 d = uv - e.xy;',
    '  vec2 q = vec2(r.x * d.x + r.y * d.y, -r.y * d.x + r.x * d.y) / e.zw;',
    '  float a = 1.0 - smoothstep(uBlushInner, 1.0, length(q));',
    '  return a * (1.0 - smoothstep(r.z - 0.012, r.z, uv.y));',
    '}',
    'void main() {',
    // Mip bias softens the mask edges as much as the camera image itself is blurred.
    '  vec4 m = texture2D(uMask, vUv, uMaskBias);',
    '  m.r = min(m.r * uLipFill, 1.0);',
    '  float blushM = uBlushDyn > 0.5 ? max(blushEll(vUv, uBlushE0, uBlushR0), blushEll(vUv, uBlushE1, uBlushR1)) : m.g;',
    // Video look only (applicationProfile.noseFlush): a soft flush on the nose tip in the blush colour. 0 = off, same pixels.
    '  if (uBlushNoseA > 0.0) blushM = max(blushM, uBlushNoseA * (1.0 - smoothstep(uBlushInner, 1.0, length((vUv - uBlushNose.xy) / uBlushNose.zw))));',
    // Matte/velvet (rough ~0.9): lift the falloff so the cheek edge looks powder-spread.
    // Glossy/sheer (rough ~0.16): steepen it so the patch looks creamier and tighter.
    '  float blushPow = mix(1.7, 0.5, clamp((uFaceRough.x - 0.16) / 0.74, 0.0, 1.0));',
    '  blushM = pow(max(blushM, 0.0), blushPow);',
    '  float blushA = blushM * uBlushCov; float shadowA = m.b * uShadowCov;',
    '  float lipZone = m.a * uLipOn;',
    '  vec2 suv = vec2(1.0 - gl_FragCoord.x / uViewport.x, 1.0 - gl_FragCoord.y / uViewport.y);',
    // Skin mask read where this face point was when the mask was made (foundSegWarp), so it moves with the face.
    '  vec2 fuv = mix(suv, vSeg, uSegWarp);',
    '  vec4 m2 = texture2D(uMask2, vUv, uMaskBias);',
    '  vec4 m3 = texture2D(uMask3, vUv, uMaskBias);',
    '  float hlMask = uHlLegacy > 0.5 ? m2.r : clamp(dot(m3, uHlAreas), 0.0, 1.0);',
    '  float cg = m2.g;',
    '#ifdef XFADE',
    '  if (uContourMix < 0.999) cg = mix(texture2D(uMask2Prev, vUv, uMaskBias).g, m2.g, uContourMix);',
    '#endif',
    '  float hlA = hlMask * uHlCov; float contourA = cg * uContourCov; float darkA = m2.b * uShadow2Cov;',
    // 11-17 layered product shadow: inner corner sheer, outer V and crease packed (the same colour twice, or the
    // second colour). The lid mask m.b runs 1 at the lash line to ~0.45 at the crease. Video looks keep their masks.
    '  if (uShadowZoned > 0.5 && (shadowA > 0.002 || darkA > 0.002)) {',
    '    vec2 sp = shadowSpan(vUv); float sT = sp.x;',
    '    shadowA *= mix(uShadowInnerSheer, 1.0, smoothstep(-0.05, 0.45, sT));',
    // Soft top: the packed pass fades out well inside the wash edge, so the crease never becomes a drawn line.
    // The crease band is placed by height above the eye (sp.y, eye widths), not by the wash value, whose top edge is steep.
    '    float lidIn = smoothstep(0.0, 0.55, m.b);',
    '    float cy = (sp.y - 0.12) / 0.1;',
    '    float creaseW = exp(-cy * cy) * smoothstep(0.15, 0.65, sT);',
    '    float outerV = smoothstep(0.45, 1.05, sT) * (1.0 - smoothstep(1.05, 1.3, sT)) * (1.0 - smoothstep(0.12, 0.3, sp.y));',
    // Under the eye (below the corner line) the packed pass stays a thin trace, or the outer corner reads as a bruise.
    '    float upW = smoothstep(-0.03, 0.08, sp.y);',
    '    float depthW = lidIn * mix(0.3, 1.0, upW) * max(outerV, 0.7 * creaseW);',
    // Of the look mask only the lower-lash stroke is kept (its outer-corner disc spills onto the temple).
    '    darkA = max(0.5 * m2.b * (1.0 - upW), depthW) * uShadow2Cov;',
    '  }',
    // Forehead only (atlas v above the brows): bangs and hair are not skin, the highlight stays off them. Read where this face
    // point was when the mask was made (fuv), like the other mask reads. Cheeks and nose keep their own occlusion gate below.
    '  if (uHlNat > 0.5 && uHlSkinOn > 0.5) {',
    '    float hlForehead = smoothstep(0.745, 0.775, vUv.y);',
    '    hlA *= mix(1.0, smoothstep(uHlSkin.x, uHlSkin.y, texture2D(uFoundSkin, fuv).r), hlForehead);',
    '  }',
    // Turned head: the far jaw's UV stretches onto the near cheek. Drop that side. Nose shading stays (uJawCullOn is 0).
    '  if (uJawCullOn > 0.5) {',
    // Jaw part of the atlas = all but the nose box (|u - 0.5| < 0.14, v > 0.34): the nose shading wraps the nostril wing down to
    // v 0.41, and the jaw ribbon never comes within |u - 0.5| < 0.3 above v 0.3. The turn cull and the floor must not touch the nose.
    '    float jawZone = 1.0 - smoothstep(0.28, 0.34, vUv.y) * (1.0 - smoothstep(0.14, 0.18, abs(vUv.x - 0.5)));',
    '    float hideL = smoothstep(0.08, 0.25, uJawYaw) * (1.0 - smoothstep(0.42, 0.52, vUv.x));',
    '    float hideR = smoothstep(0.08, 0.25, -uJawYaw) * smoothstep(0.48, 0.58, vUv.x);',
    '    contourA *= 1.0 - max(hideL, hideR) * jawZone;',
    // Skin mask cuts hair / neck / background; uJawFloor keeps a lagging mask edge from emptying an uncovered jaw side.
    '    if (uFoundSkinOn > 0.5) contourA *= mix(1.0, max(texture2D(uFoundSkin, fuv).r, vUv.x < 0.5 ? uJawFloor.x : uJawFloor.y), jawZone);',
    '  }',
    '  float foundA = m2.a * uFoundCov;',
    // Softened by the camera's own blur like the lip outline. Now used only by the inner-corner pearl (b); the lashes (g) and
    // the liner (r) are read sharp below (11-06, user: no blur on the lashes).
    // 3×3 binomial at the measured blur width (5 taps at half of it still left lashes crisp on a
    // σ 2.5 px blurred frame); only read where the eye canvas is on.
    '  vec4 eyeC = vec4(0.0);',
    '  if (uEyeRect.x > -1.0) {',
    '    vec2 eo = uTexel * uEyeSoft;',
    '    eyeC = 4.0 * eyeAt(suv)',
    '      + 2.0 * (eyeAt(suv + vec2(eo.x, 0.0)) + eyeAt(suv - vec2(eo.x, 0.0)) + eyeAt(suv + vec2(0.0, eo.y)) + eyeAt(suv - vec2(0.0, eo.y)))',
    '      + eyeAt(suv + eo) + eyeAt(suv - eo) + eyeAt(suv + vec2(eo.x, -eo.y)) + eyeAt(suv + vec2(-eo.x, eo.y));',
    '    eyeC /= 16.0;',
    '  }',
    // Eyeliner (10-29): one flat ink, no finish. The camera-matched blur (eyeC) would spread a thin band and lower its
    // peak (a faint grey line), so the liner gets only a half-texel read against stair steps, then any texel the
    // drawn band covers past about half is snapped to full coverage, so the core is opaque even on a thin line.
    '  float linerR = 0.0;',
    '  if (uEyeRect.x > -1.0) {',
    '    vec2 ao = uTexel * uLinerAA;',
    '    linerR = (4.0 * eyeAt(suv).r + eyeAt(suv + vec2(ao.x, 0.0)).r + eyeAt(suv - vec2(ao.x, 0.0)).r + eyeAt(suv + vec2(0.0, ao.y)).r + eyeAt(suv - vec2(0.0, ao.y)).r) / 8.0;',
    // 11-16: the wider read (uLinerAA grows with TUNING.linerEdgeSoft) softens both edges; the lower threshold keeps the core opaque.
    '    linerR = smoothstep(0.03, 0.5, linerR);',
    '  }',
    // Smudge (geometry.linerSoftness): blend toward a wide read of the same drawn path. 0 leaves the line as is.
    '  if (uEyeRect.x > -1.0 && uLinerSoft > 0.001) {',
    '    vec2 so = uTexel * uEyeSoft * (2.0 + 3.0 * uLinerSoft);',
    '    float wide = (4.0 * eyeAt(suv).r',
    '      + 2.0 * (eyeAt(suv + vec2(so.x, 0.0)).r + eyeAt(suv - vec2(so.x, 0.0)).r + eyeAt(suv + vec2(0.0, so.y)).r + eyeAt(suv - vec2(0.0, so.y)).r)',
    '      + eyeAt(suv + so).r + eyeAt(suv - so).r + eyeAt(suv + vec2(so.x, -so.y)).r + eyeAt(suv + vec2(-so.x, so.y)).r) / 16.0;',
    // The wide read alone would just fade a thin line; boost it so the spread pigment stays dark near the line.
    '    linerR = max(linerR, mix(linerR, min(wide * (1.0 + 2.5 * uLinerSoft), 1.0), uLinerSoft));',
    '  }',
    // Mascara and attached lashes (11-06, user: no camera blur, sharp): the camera-matched read above cut a 1 px strand
    // to a quarter of its darkness (headless: mascara on vs off darkened no pixel by 40/255). Same read as the liner:
    // half-texel anti-aliasing against stair steps only (no widening), then a texel the strand covers past about half is opaque.
    '  float lashG = 0.0;',
    '  if (uEyeRect.x > -1.0) {',
    '    vec2 lo = uTexel * 0.5;',
    '    lashG = (4.0 * eyeAt(suv).g + eyeAt(suv + vec2(lo.x, 0.0)).g + eyeAt(suv - vec2(lo.x, 0.0)).g + eyeAt(suv + vec2(0.0, lo.y)).g + eyeAt(suv - vec2(0.0, lo.y)).g) / 8.0;',
    '    lashG = min(1.0, lashG * 1.5);',   // 11-07: no opaque snap (it made every strand a blunt black line)
    // 11-16: soft shadow band where the strands are dense (their roots): the lashes grow out of a dense line, not off bare skin.
    '    lashG = max(lashG, smoothstep(0.10, 0.34, eyeC.g) * uLashBand);',
    // 11-16: strand tips (pale part) take the camera's blur like a real lash tip; roots and bodies stay sharp.
    '    lashG = max(lashG, min(1.0, eyeC.g * 2.2) * (1.0 - smoothstep(0.35, 0.65, lashG)) * 0.6);',
    '  }',
    '  float linerA = linerR * uLinerCov; float mascaraA = lashG * mix(uMascaraCov, max(uMascaraCov, uLashCore), smoothstep(0.55, 0.9, lashG)); float innerA = eyeC.b * uInnerCov;',
    '  float browG = uEyeRect.x > -1.0 ? browAt(suv) : 0.0;',
    '  if (uBrowCov > 0.0 && uEyeRect.x > -1.0) {',
    '    vec2 bo = uTexel * uBrowSoft;',
    '    browG = (4.0 * browAt(suv) + 2.0 * (browAt(suv + vec2(bo.x, 0.0)) + browAt(suv - vec2(bo.x, 0.0)) + browAt(suv + vec2(0.0, bo.y)) + browAt(suv - vec2(0.0, bo.y)))',
    '      + browAt(suv + bo) + browAt(suv - bo) + browAt(suv + vec2(bo.x, -bo.y)) + browAt(suv + vec2(-bo.x, bo.y))) / 16.0;',
    '  }',
    '  float browA = browG * uBrowCov * mix(0.9, 1.0, clamp(normalize(vNormal).z, 0.0, 1.0));',
    'float browZone = 0.0;',
    'if (uBrowCov > 0.0 && uEyeRect.x > -1.0) {',
    // 11-17 v3: the zone only says where hairs may take colour (the hair test draws the real edge), so it fades over a third of
    // the brow height: no polygon outline on the skin, and stray hairs just outside the landmark ring still get some colour.
    '    vec2 zo = uTexel * max(2.0, uBrowZoneSoft * uBrowHpx);',
    '    browZone = (4.0 * browZoneAt(suv) + 2.0 * (browZoneAt(suv + vec2(zo.x, 0.0)) + browZoneAt(suv - vec2(zo.x, 0.0)) + browZoneAt(suv + vec2(0.0, zo.y)) + browZoneAt(suv - vec2(0.0, zo.y)))',
    '      + browZoneAt(suv + zo) + browZoneAt(suv - zo) + browZoneAt(suv + vec2(zo.x, -zo.y)) + browZoneAt(suv + vec2(-zo.x, zo.y))) / 16.0;',
    '}',
    'if (uEyeHole > 0.5) browZone = 0.0;',
    // Eye-opening triangles carry only lashes (no shadow feather or lip band on the eyeball).
    '  if (uCap > 0.5) {',
    '    m = vec4(0.0); blushA = 0.0; shadowA = 0.0; lipZone = 0.0; hlA = 0.0; contourA = 0.0; linerA = 0.0; mascaraA = 0.0; darkA = 0.0; innerA = 0.0; browA = 0.0;',
    '    foundA = vUv.y * (1.0 - smoothstep(uCapFade, 1.0, vUv.x)) * uFoundCov;',
    '  }',
    // Jawline skirt (outside the mesh): ribbon weight at the outline (vUv.y), fading outward (vUv.x); face skin only, no floor.
    '  if (uJawCap > 0.5) {',
    '    m = vec4(0.0); blushA = 0.0; shadowA = 0.0; lipZone = 0.0; hlA = 0.0; linerA = 0.0; mascaraA = 0.0; darkA = 0.0; innerA = 0.0; browA = 0.0; foundA = 0.0;',
    '    contourA = vUv.y * (1.0 - smoothstep(0.35, 1.0, vUv.x)) * uContourCov;',
    '    contourA *= uFoundSkinOn > 0.5 ? texture2D(uFoundSkin, fuv).r : 0.0;',
    '  }',
    '  if (uEyeHole > 0.5) { blushA = 0.0; shadowA = 0.0; lipZone = 0.0; hlA = 0.0; contourA = 0.0; linerA = 0.0; darkA = 0.0; innerA = 0.0; foundA = 0.0; browA = 0.0; }',
    '  if (lipZone + blushA + shadowA + hlA + contourA + linerA + mascaraA + darkA + innerA + foundA + browA + browZone * uBrowCov < 0.002) discard;',
    '  vec3 cam = toLin(texture2D(uVideo, suv).rgb);',
    '  vec3 n = normalize(vNormal); vec3 v = vec3(0.0, 0.0, 1.0); vec3 l = normalize(uLightDir);',
    '  float lipM = 0.0; float lipEdgeW = 0.0; float redN = 0.0; vec3 lipFormN = n; vec3 lipBaseN = n; vec3 lipDetailN = n; vec3 camN = cam;',
    '  vec2 lipDG = vec2(0.0);',
    '  float skinRefW = 0.0; float lipDepth = 0.0;',
    '  float lN = lum(cam);',
    '  float wideL = lN; float hlCap = 0.0; float hlPeak = 0.0; float hlWide = 0.0; float hlSpark = 0.0;',
    '  if (lipZone > 0.002) {',
    // Neighbors: local mean brightness (lip volume vs. wrinkles) and a denoised color for the edge test.
    '    vec2 o = uTexel * 1.5;',
    '    vec3 c1 = toLin(texture2D(uVideo, suv + vec2(o.x, 0.0)).rgb);',
    '    vec3 c2 = toLin(texture2D(uVideo, suv - vec2(o.x, 0.0)).rgb);',
    '    vec3 c3 = toLin(texture2D(uVideo, suv + vec2(0.0, o.y)).rgb);',
    '    vec3 c4 = toLin(texture2D(uVideo, suv - vec2(0.0, o.y)).rgb);',
    '    lN = 0.25 * (lum(c1) + lum(c2) + lum(c3) + lum(c4));',
    '    redN = redness(c1 + c2 + c3 + c4);',
    '    camN = 0.2 * (cam + c1 + c2 + c3 + c4);',
    // Relative brightness step across 3 px (video coordinates, like the form gradient below): the lip's own lines.
    '    lipDG = vec2(lum(c1) - lum(c2), lum(c3) - lum(c4)) / max(lN, 1e-4);',
    '    vec3 e1 = toLin(texture2D(uVideo, suv + uTexel * 3.0).rgb), e2 = toLin(texture2D(uVideo, suv - uTexel * 3.0).rgb);',
    '    vec3 e3 = toLin(texture2D(uVideo, suv + vec2(uTexel.x, -uTexel.y) * 3.0).rgb), e4 = toLin(texture2D(uVideo, suv + vec2(-uTexel.x, uTexel.y) * 3.0).rgb);',
    '    wideL = 0.25 * (lum(e1) + lum(e2) + lum(e3) + lum(e4));',
    // Light reflected by the lip: brighter than the lip and desaturated, and either a peak over the
    // local 3px mean or a wide reflection far above the lip mean. It is white, not red, but it is
    // still lip: it keeps the paint, and below it becomes the gloss and crease detail (device 10-25:
    // reflections were read as skin and left unpainted).
    '    float meanL0 = max(uLipMeanLum, 1e-3);',
    '    float camL0 = max(lum(cam), 1e-4);',
    '    float camSat = (max(cam.r, max(cam.g, cam.b)) - min(cam.r, min(cam.g, cam.b))) / max(max(cam.r, max(cam.g, cam.b)), 1e-4);',
    '    float desat = 1.0 - smoothstep(uHlSat.x, uHlSat.y, camSat);',
    '    hlCap = max(camL0 - uDiffuseCap * meanL0, 0.0) * desat;',
    // Peak: narrow reflection on a ridge or crease edge (the lip surface). Wide: the bare lip's wet shine.
    '    hlPeak = max(camL0 - uHlLocal * wideL, 0.0) * desat;',
    // Sparkle: a small spot brighter than its 3 px surround and whiter than its 4 neighbours. On a red lip a reflection is still
    // pinkish (median linear saturation 0.4–0.8 on 5 still faces), so the absolute hlSat test missed 95% of them on a lined lip.
    '    vec3 cR = c1 + c2 + c3 + c4;',
    '    float satR = (max(cR.r, max(cR.g, cR.b)) - min(cR.r, min(cR.g, cR.b))) / max(max(cR.r, max(cR.g, cR.b)), 1e-4);',
    '    hlSpark = max(camL0 - wideL, 0.0) * smoothstep(1.0, uHlLocal, camL0 / max(wideL, 1e-4)) * smoothstep(0.0, 0.1, satR - camSat);',
    '    hlWide = max(camL0 - uHlBlown * meanL0, 0.0) * desat;',
    // Teeth near the inner line: pale and bright at 1.5 px and 3 px alike (TUNING.teeth).
    '    float teethW = 0.0;',
    '    if (uTeethOn > 0.5) {',
    '      vec2 zone = mouthZone(suv * uViewport);',
    '      if (zone.y > 0.01) {',
    // A thin teeth band (a few px tall) has lip above and below it, so the 4-neighbour mean stays red. Inside the drawn
    // inner ring of an open mouth, the two neighbours along the mouth are enough; elsewhere (the lip side, closed lips with
    // their thin seam, a wet lower-lip streak) all four must be pale. The pixel itself must be pale too.
    '        vec2 ax = uLipCenter.zw * uTexel * 1.5;',
    '        float rA = max(redness(toLin(texture2D(uVideo, suv + ax).rgb)), redness(toLin(texture2D(uVideo, suv - ax).rgb)));',
    '        float redT = max(redness(cam), uMouthOpen * zone.x > 0.5 ? rA : redN);',
    '        float raw = (1.0 - smoothstep(uTeethRed.x * uLipRed, uTeethRed.y * uLipRed, redT)) * smoothstep(uTeethBright.x, uTeethBright.y, lN / meanL0);',
    '        teethW = smoothstep(uTeethFirm.x, uTeethFirm.y, raw) * zone.y;',
    '        if (uMouthOpen * zone.x > 0.5) {',
    '          float hiC = max(cam.r, max(cam.g, cam.b));',
    '          float satC = (hiC - min(cam.r, min(cam.g, cam.b))) / max(hiC, 1e-4);',
    '          float holePale = 1.0 - smoothstep(uTeethSat.x, uTeethSat.y, satC);',
    '          float holeNotRed = 1.0 - smoothstep(uTeethRed.x * uLipRed, uTeethRed.y * uLipRed, redness(cam));',
    '          teethW = max(teethW, holePale * holeNotRed);',
    '        }',
    '      }',
    '    }',
    // Outer edge and open-mouth hole from the screen-space outline, softened as much as the camera
    // image is blurred; the UV mask only adds the inner and corner fades. No per-pixel redness test:
    // at close range it grew lumps along the line (10-25). Reflections are inside the outline, so lip.
    '    vec2 so = uTexel * uOutlineSoft;',
    '    float o0 = outlineAt(suv);',
    // 9 taps (11-13: the 5-tap cross turned a wider radius into a 3-step ramp): centre 4, sides 2, diagonals 1 (at 0.707 of the radius), /16.
    '    float soft = edgeSoft(suv, so);',
    // Open mouth: do not let the soft average smear paint into the hole (teeth / inner mouth).
    '    float inside = mix(soft, o0, uMouthOpen * (1.0 - smoothstep(0.18, 0.55, o0)));',
    '    lipM = m.r * inside * (1.0 - teethW);',
    // Open mouth, along the inner line only (outline G): teeth (redness under the lip/skin midpoint, pale, not a small
    // peak like a lip reflection) and the dark mouth come out of the paint.
    '    if (uTeethGuard > 0.5) {',
    '      float band = outline2(suv).g;',
    '      float hiN = max(camN.r, max(camN.g, camN.b));',
    '      float satN = (hiN - min(camN.r, min(camN.g, camN.b))) / max(hiN, 1e-4);',
    '      float notRed = (1.0 - smoothstep(mix(uSkinRed, uLipRed, 0.15), mix(uSkinRed, uLipRed, 0.5), redN)) * uRefine;',
    '      float pale = 1.0 - smoothstep(uTeethSat.x, uTeethSat.y, satN);',
    '      float flatL = 1.0 - smoothstep(0.0, 0.06 * meanL0, hlPeak);',
    '      float dark = 1.0 - smoothstep(0.6 * uTeethDark * meanL0, uTeethDark * meanL0, lN);',
    '      lipM *= 1.0 - band * max(notRed * pale * flatL, dark);',
    '    }',
    // Overlip: the part of the paint outside the landmark outline lies on skin, not lip. Its share
    // (0 on the lip, 1 on the band) picks the bare-skin reference below, and highlights seen there are
    // skin shine, not lip shine.
    '    float insideBase = edgeSoftBase(suv, so);',
    '    skinRefW = clamp((inside - insideBase) / max(inside, 1e-3), 0.0, 1.0);',
    '    hlCap *= 1.0 - skinRefW; hlPeak *= 1.0 - skinRefW; hlWide *= 1.0 - skinRefW; hlSpark *= 1.0 - skinRefW;',
    // Lip form: the blurred form field says how deep inside each lip (1 deep inside, ~0.5 on its line)
    // and its slope points into the lip, so each lip is a rounded body whose normal tilts outward
    // toward its line (≈ 1 at the line, scaled by the rise width). Video coordinates run left and down
    // on the mirrored screen, hence the sign.
    '    if (lipM > 0.002) {',
    '      vec2 e = uTexel * uFormStep.x;',
    '      float h0 = formAt(suv);',
    '      vec2 grad = vec2(formAt(suv + vec2(e.x, 0.0)) - formAt(suv - vec2(e.x, 0.0)), formAt(suv + vec2(0.0, e.y)) - formAt(suv - vec2(0.0, e.y))) * 0.5 * uFormStep.y;',
    '      lipEdgeW = 1.0 - smoothstep(0.5, 0.97, h0);',
    '      lipDepth = h0;',
    // The mesh normal already tilts the lower lip up and the upper lip down (20–60°, coarse lip
    // vertices), which pushed a frontal-light highlight to the lower rim: its up/down part comes from
    // the mouth's mean orientation (a little of its own), while left/right keeps the mesh, so the lips
    // still wrap around the teeth and a turned face shows its near side. Tilt saturates at the line
    // (a steep tilt there drew a dark ring, LaPa 10-25).
    '      lipBaseN = normalize(vec3(n.x, mix(uMouthN.y, n.y, 0.3), n.z));',
    '      vec2 tilt = grad * inversesqrt(1.0 + dot(grad, grad)) * uFormTilt * uFormOn;',
    '      lipFormN = normalize(lipBaseN + vec3(tilt.x, tilt.y, 0.0));',
    // Detail: the camera's own lip lines on top of the form. Off near the outline and the inner line, where the step is lip vs
    // skin or teeth, and below the camera grain, where it is noise.
    '      vec2 dT = lipDG * uLipDetail * smoothstep(uDetailNoise.x, uDetailNoise.y, length(lipDG)) * smoothstep(0.55, 0.8, h0) * uFormOn;',
    '      dT *= inversesqrt(1.0 + dot(dT, dT));',
    '      lipDetailN = normalize(lipFormN + vec3(dT.x, dT.y, 0.0));',
    '    }',
    '  }',
    // Hand / cup / hair-on-eyes: clip color makeup to face-skin pixels only while that region looks covered.
    // Gate 1 leaves the amount unchanged (no occlusion). Foundation keeps its own bangs / lower-face path.
    '  if (uOccOn > 0.5) {',
    '    float occSkin = texture2D(uFoundSkin, fuv).r;',
    '    lipM *= mix(occSkin, 1.0, uOccGate.x);',
    '    blushA *= mix(occSkin, 1.0, uOccGate.z); hlA *= mix(occSkin, 1.0, uOccGate.z);',
    '    contourA *= mix(occSkin, 1.0, uOccGate.z);',
    '    shadowA *= mix(occSkin, 1.0, uOccGate.y); linerA *= mix(occSkin, 1.0, uOccGate.y); mascaraA *= mix(occSkin, 1.0, uOccGate.y);',
    '    darkA *= mix(occSkin, 1.0, uOccGate.y); innerA *= mix(occSkin, 1.0, uOccGate.y);',
    '  }',
    '  if (lipM + blushA + shadowA + hlA + contourA + linerA + mascaraA + darkA + innerA + foundA + browA + browZone * uBrowCov < 0.002) discard;',
    '  vec3 col = cam;',
    // Face → eyes → lips, each a product layer over the camera (a mixed product color shaded by the
    // camera brightness), so intensity 0 leaves the pixel as it was.
    // Foundation: opaque share = the product color shaded by the camera (the skin's color variation is covered); translucent
    // share = the skin filtered by the pigment (its own color shows through). Coverage moves between the two.
    // Look skin: the foundation mask cuts the whole landmark brow, so the bare skin of a brow tail kept its old tone next to the
    // graded skin (a yellow-grey patch, 11-17 pair render). The brow ring (browZone) gets the foundation back off the hairs.
    '  if (uSkinTone + uSkinClean + uSkinWide + uSkinEven > 0.001 && browZone > 0.002)',
    '    foundA = max(foundA, uFoundCov * min(1.0, 3.0 * browZone) * (1.0 - smoothstep(0.06, 0.25, 1.0 - lum(cam) / max(uSkinMeanLum, 1e-3))));',
    '  if (foundA > 0.002) {',
    // Landmark oval includes bangs. Prefer selfie-multiclass face skin (class 3); brightness gate is fallback only.
    '    float skinM = uFoundSkinOn > 0.5 ? texture2D(uFoundSkin, fuv).r : smoothstep(uFoundHair.x, uFoundHair.y, lum(cam) / max(uSkinMeanLum, 1e-3));',
    // Lower face: the mask is a screen-space texture a few frames old, so on a moving head its edge lags the face. Below the eyes the
    // paint keeps a floor (uFoundFloor, 0 while a hand or hair covers the lower face, and 0 without a mask) and follows the landmark
    // outline instead. The forehead cap and the upper face keep the mask.
    '    if (uCap < 0.5) skinM = max(skinM, uFoundFloor * (1.0 - smoothstep(uFoundLowerV.x, uFoundLowerV.y, vUv.y)));',
    '    foundA *= skinM;',
    // Tone gate: pixels whose colour (chromaticity, not brightness) is far from this face's skin get no foundation: coloured bangs
    // the mask missed. Brightness is left out so highlights and shadows on skin keep their coverage.
    '    float fdC = length(cam / max(lum(cam), 1e-4) - uSkinColor / max(lum(uSkinColor), 1e-4));',
    // Specular highlights shift toward white (less saturated than the skin); coloured bangs shift away from it (more saturated).
    // Only the second kind is cut, or the bright nose and cheeks turn into blotches.
    '    float fdSat = length(cam / max(lum(cam), 1e-4) - 1.0) / max(length(uSkinColor / max(lum(uSkinColor), 1e-4) - 1.0), 1e-3);',
    '    foundA *= 1.0 - smoothstep(uFoundTone.x, uFoundTone.y, fdC * smoothstep(0.9, 1.1, fdSat));',
    '    float skinW = clamp(foundA / max(uFoundCov, 1e-3), 0.0, 1.0);',
    // Later layers (blush, contour) read the evened skin too; the lip keeps its own camera detail.
    '    if (uSkinClean > 0.001) { cam = mix(cam, skinClean(cam, suv), skinW * uSkinClean * (1.0 - smoothstep(0.0, 0.3, lipZone))); col = cam; }',
    // Only the brow hairs are kept out of the evening: the bare skin inside the brow shape (a tail drawn past the real brow)
    // otherwise kept its old tone and showed as a yellow-grey patch next to the evened skin (11-17 pair render).
    '    float browHair = browA * smoothstep(0.06, 0.25, 1.0 - lum(cam) / max(uSkinMeanLum, 1e-3));',
    '    if (uSkinWide > 0.001) {',
    '      float feature = max(lipZone, max(browHair, max(linerA, max(mascaraA, shadowA))));',
    '      cam = mix(cam, skinCleanWide(cam, suv), skinW * uSkinWide * (1.0 - smoothstep(0.0, 0.15, feature))); col = cam;',
    '    }',
    // Frequency separation: only the low band moves (redness and blotches toward the face's mean hue, dark patches a little
    // lighter); cam - low, the fine texture, is added back, so pores, hair and creases stay.
    '    if (uSkinEven > 0.001) {',
    '      float featureE = max(lipZone, max(browHair, max(linerA, max(mascaraA, shadowA))));',
    '      vec3 low = skinLowPass(cam, suv);',
    '      float lowL = lum(low);',
    '      vec3 even = uSkinColor / max(lum(uSkinColor), 1e-4) * (lowL + 0.25 * max(uSkinMeanLum - lowL, 0.0));',
    // A white or grey low band is not skin (hair clips, window light inside the mask); specular points blur out of it.
    '      float lowSat = length(low / max(lowL, 1e-4) - 1.0) / max(length(uSkinColor / max(lum(uSkinColor), 1e-4) - 1.0), 1e-3);',
    '      cam = max(cam + (mix(low, even, uSkinEven) - low) * skinW * smoothstep(0.3, 0.6, lowSat) * (1.0 - smoothstep(0.0, 0.15, featureE)), vec3(0.0)); col = cam;',
    '    }',
    '    vec3 pigment = layer(cam, uFoundAlbedo, uSkinMeanLum, uFoundShadeMax);',
    '    vec3 film = cam * sqrt(clamp(uFoundAlbedo / uPaperWhite, 0.0, 1.0));',
    '    col = mix(col, mix(film, pigment, uFoundOpaque), foundA);',
    // Skin grade: the tint's hue always, its lift only on skin darker than the tint, and the foundation may not brighten a
    // pale face past a small step (a bright photo times the product colour turned the face into a white mask).
    '    if (uSkinTone > 0.001) {',
    '      float lift = clamp((lum(toLin(uSkinTint)) - uSkinMeanLum - 0.1) * 5.0, 0.0, 1.0);',
    '      col *= mix(1.0, min(1.0, lum(cam) * (1.08 + 0.6 * lift) / max(lum(col), 1e-4)), skinW);',
    // Keep half of the wearer's own skin colour: another person's look foundation evens the tone, it does not repaint it.
    '      col = mix(col, cam / max(lum(cam), 1e-4) * lum(col), 0.5 * skinW);',
    '      vec3 graded = toLin(softLight(toSrgb(col), uSkinTint));',
    '      graded *= mix(lum(col), lum(graded), lift) / max(lum(graded), 1e-4);',
    '      col = mix(col, graded, skinW * uSkinTone);',
    '    }',
    '  }',
    // Volume: 0 where the surface turns away, 1 where it faces the camera (blended toward the light by trust in it).
    '  float volFace = mix(clamp(n.z, 0.0, 1.0), clamp(dot(n, l), 0.0, 1.0), uLightConf * uVolLight);',
    '  contourA *= clamp(1.0 + uVolume.x * (0.7 - volFace), 0.6, 1.5);',
    '  hlA *= clamp(1.0 + uVolume.y * (volFace - 0.7), 0.7, 1.4);',
    '  if (contourA > 0.002) col = mix(col, powder(cam, uContourAlbedo), contourA);',
    '  if (uContourDebug > 0.5) col = mix(col, uJawCap > 0.5 ? vec3(0.0, 1.0, 1.0) : vec3(1.0, 0.0, 1.0), clamp(contourA * 1.25, 0.0, 1.0));',
    '  if (blushA > 0.002) {',
    // Colour blend (the blush hue at this pixel's own brightness): visible colour without covering the skin texture.
    // Half the blush chroma over the skin's own (a full linear-chroma swap turned the cheeks neon), with a soft start at the rim.
    '    if (uBlushColor > 0.001) {',
    '      float wc = blushA * uBlushColor; wc = wc * wc / (wc + 0.15);',
    '      vec3 hueB = mix(col / max(lum(col), 1e-4), uBlushAlbedo / max(lum(uBlushAlbedo), 1e-4), 0.5) * lum(col);',
    '      col = mix(col, hueB, clamp(wc, 0.0, 1.0));',
    '    }',
    '    if (uBlushSoft > 0.001) col = mix(col, toLin(softLight(toSrgb(col), toSrgb(uBlushAlbedo))), 1.0 - exp(-blushA * uBlushSoft));',
    '    else col = mix(col, powder(cam, uBlushAlbedo), blushA);',
    '    col += uBlushAlbedo * uLightColor * powderSheen(n, l, v, uFaceRough.x) * blushA;',
    '  }',
    // Highlighter: a little of its light color, then its own sheen and shimmer where the face meets the light.
    '  if (hlA > 0.002 && uHlNat > 0.5) {',
    // Natural: light on the skin, not paint on top of it. The lift multiplies the pixel (its colour and fine texture stay), is
    // smaller where the skin is already bright relative to the face (bright room, a real highlight, no blown-out patch), and the
    // sheen / glints are the pixel's own colour, slightly desaturated: never a white add.
    '    float skinRel = lum(col) / max(uSkinMeanLum, 1e-3);',
    '    float room = (1.0 - smoothstep(uHlHead.x, uHlHead.y, pow(max(lum(col), 1e-4), 0.4545))) * (1.0 - 0.6 * smoothstep(uHlRel.x, uHlRel.y, skinRel));',
    '    float lobe = powderSheen(n, l, v, uFaceRough.z);',
    '    vec3 hue = clamp(uHlAlbedo / max(lum(uHlAlbedo), 1e-3), 0.0, 2.0);',
    '    col *= 1.0 + hlA * room * uHlLift.x * mix(vec3(1.0), hue, uHlLift.y);',
    '    vec3 soft = mix(col, vec3(lum(col)), 0.35);',
    '    col += soft * lobe * hlA * room * uHlGloss.x;',
    '    vec2 gc = floor(vUv * uHlGlintScale);',
    '    float gh = hash(gc);',
    '    if (uHlFlake > 0.0 && gh >= uHlGlintDensity) {',
    '      vec2 gf = fract(vUv * uHlGlintScale) - vec2(0.3 + 0.4 * hash(gc + 2.7), 0.3 + 0.4 * hash(gc + 5.3));',
    '      float gr = 1.0 - smoothstep(0.1, 0.5, length(gf));',
    '      vec3 fn = normalize(n + (vec3(hash(gc + 1.3), hash(gc + 7.1), hash(gc + 3.7)) - 0.5) * 0.9);',
    '      float gs = pow(max(dot(fn, normalize(l + v)), 0.0), 20.0);',
    '      col += soft * uHlGloss.y * uHlFlake * gr * gs * hlA * room;',
    '    }',
    // Video-look glow remains independent of the natural product highlighter. At zero the product path is unchanged.
    '    if (uHlGlow > 0.001) {',
    '      float gm = glowMask(suv, lN);',
    '      col = mix(col, vec3(1.0) - (vec3(1.0) - col) * (vec3(1.0) - uHlAlbedo), clamp(hlA * uHlGlow * mix(0.3, 1.0, gm), 0.0, 1.0));',
    '      col += uLightColor * (0.35 * gm * gm) * hlA * uHlGlow;',
    '    }',
    '  } else if (hlA > 0.002) {',
    '    col = mix(col, layer(cam, uHlAlbedo, uSkinMeanLum, 1.6), 0.35 * hlA);',
    '    if (uHlGlow > 0.001) {',
    '      float gm = glowMask(suv, lN);',
    '      col = mix(col, vec3(1.0) - (vec3(1.0) - col) * (vec3(1.0) - uHlAlbedo), clamp(hlA * uHlGlow * mix(0.3, 1.0, gm), 0.0, 1.0));',
    '      col += uLightColor * (0.35 * gm * gm) * hlA * uHlGlow;',
    '    }',
    '    col += mix(uHlAlbedo, vec3(1.0), 0.3) * uLightColor * powderSheen(n, l, v, uFaceRough.z) * hlA + vec3(uHlFlake * flake(vUv, n, l, v) * uLightStrength) * hlA;',
    '  }',
    '  if (shadowA > 0.002) {',
    '    vec3 tint = clamp(uShadowAlbedo / max(uPaperWhite, 1e-3), 0.0, 1.0);',
    '    float hasPearl = step(0.001, uShadowFlakeDensity);',
    '    float isGloss = max((1.0 - hasPearl) * (1.0 - step(0.97, uFaceRough.y)), uShadowMetal);',
    '    col = mix(col, uShadowZoned > 0.5 ? shadowPack(col, cam, uShadowAlbedo) : col * tint, shadowA);',
    // Video looks: the sheen and pearl below, as before. Product shadows get theirs after both colour passes (11-17 v2).
    '    if (uShadowZoned < 0.5) {',
    // Metallic: the sheen and the pearl take the shade's own hue (bronze, rose gold), not a near-white.
    '    vec3 metalTint = mix(uShadowAlbedo / max(max(uShadowAlbedo.r, max(uShadowAlbedo.g, uShadowAlbedo.b)), 0.05), vec3(1.0), 0.25);',
    '    col += mix(mix(uShadowAlbedo, vec3(1.0), 0.85), metalTint, uShadowMetal) * uLightColor * shadowSheen(n, l, v, uFaceRough.y) * uShadowSpec * isGloss * 2.2 * shadowA;',
    '    float pearlW = lidPearlFade(m.b);',
    '    vec3 pearl = mix(mix(uShadowAlbedo, vec3(0.93, 0.96, 1.0), 0.62), metalTint, uShadowMetal);',
    '    if (uLidSparkle > 0.5) {',
    '      float grain = lidGrain2(vUv) * uLidOpen;',
    '      vec3 lS = normalize(mix(vec3(0.0, 0.25, 1.0), l, uLightConf));',
    '      float spec = uLidGlitter > 0.5 ? lidGlint(grain, vUv, n, v) * uLidGlitterGain : lidShimmer2(grain, vUv, n, lS, v) * uLidShimmerBase;',
    '      float base = 0.85 * mix(uLidShimmerBase, uLidGlitterBase, uLidGlitter);',
    '      col += pearl * uLightColor * shadowSheen(n, lS, v, uFaceRough.y) * uShadowSpec * uLidSheen * hasPearl * pearlW * shadowA;',
    '      col += pearl * uLightColor * (hasPearl * pearlW * base * uShadowFlake * grain);',
    '      col += pearl * uLightColor * (hasPearl * pearlW * uShadowSpec * 1.4 * uShadowFlake * spec);',
    '    } else {',
    '      float grain = lidGrain(vUv);',
    '      float spec = lidFlake(vUv, n, l, v);',
    '      col += pearl * uLightColor * (hasPearl * pearlW * 0.85 * uShadowFlake * grain);',
    '      col += pearl * uLightColor * (hasPearl * pearlW * uShadowSpec * 1.4 * uShadowFlake * spec);',
    '    }',
    // Pearl without particles: the middle of the lid (mid-gradient of the shadow mask) gets brighter where its
    // normal faces the light, so the bright spot slides as the head moves. Brightness only, color kept.
    '    float lidMid = smoothstep(0.3, 0.55, m.b) * (1.0 - smoothstep(0.7, 0.95, m.b));',
    '    float lidLobe = lobeN(max(dot(n, normalize(mix(vec3(0.0, 0.25, 1.0), l, uLightConf) + v)), 0.0), 0.5);',
    '    col *= 1.0 + uPearl * lidMid * lidLobe * shadowA;',
    // Metallic: a wide foil highlight in the middle of the lid that slides with the head, in the shade's own hue.
    '    }',
    '  }',
    // Second shadow color over the first, at the outer corner and the lower lash line.
    // Product shadow (11-17): one more pass of pigment over what is there, so the two colours mix like layered powder.
    '  if (darkA > 0.002) col = mix(col, uShadowZoned > 0.5 ? shadowPack(col, cam, uShadow2Albedo) : powder(cam, uShadow2Albedo), darkA);',
    // 11-17 v3 product lid finish, after both colour passes. 1) Overlay of the camera relief over the colour: the colour
    // keeps the lid's own light and shade, folds and skin grain (crease hold deepens the darker side). 2) A micro normal
    // from that relief (brightness read as height: an approximation, no wrinkle detection). 3) One material per finish
    // (uPearlD.w): matte none; satin a wide soft sheen; shimmer micro + fine round grains; metallic a continuous foil
    // sheen on crinkle noise; glitter three sizes of flat flakes in mixed silhouettes, each its own mirror; glossy a sharp
    // white wet coat. Grains lift the colour under them (so they take its shade); only flashes add light. Every light
    // term follows the camera shade (no white highlight in a crease or in a dark room) and the room light colour.
    '  float lidPaint = max(shadowA, darkA);',
    '  if (uShadowZoned > 0.5 && lidPaint > 0.002) {',
    '    float camL = lum(cam);',
    '    vec3 rel = lidRelief(suv, camL);',
    '    float rz = rel.z - 1.0;',
    '    float detail = 0.5 + 0.5 * clamp(rz * (rz < 0.0 ? 1.0 + uPearlD.z : 1.0), -0.6, 0.6);',
    '    col = mix(col, toLin(overlayB(toSrgb(col), vec3(detail))), uPearlC.z * lidPaint);',
    '    vec3 nm = normalize(n + uPearlC.x * vec3(-rel.x, -rel.y, 0.0));',
    '    float shadeW = smoothstep(0.25, 0.9, camL / max(uSkinMeanLum, 1e-3));',
    '    float ridge = mix(1.0, smoothstep(0.9, 1.06, rel.z), min(uPearlC.x, 1.0) * 0.7);',
    // 11-17 v7: the outer V (darkA) counts as painted lid too, so the pearl reaches the outer corner.
    '    float edgeW = smoothstep(0.0, uPearlC.w, max(m.b, darkA / max(uShadow2Cov, 1e-3)));',
    // The finish shows wherever the product is (pres), not in proportion to the pigment opacity (a sheer shimmer still shines).
    '    float lit = shadeW * ridge * edgeW * smoothstep(0.02, 0.3, lidPaint);',
    '    float mode = uPearlD.w;',
    '    float isMetal = step(2.5, mode) * step(mode, 3.5); float isGlitter = step(3.5, mode) * step(mode, 4.5); float isGlossy = step(4.5, mode);',
    '    vec3 tintN = uShadowAlbedo / max(max(uShadowAlbedo.r, max(uShadowAlbedo.g, uShadowAlbedo.b)), 0.05);',
    '    vec3 lS = normalize(mix(vec3(0.0, 0.25, 1.0), l, uLightConf));',
    '    vec3 hS = normalize(lS + v);',
    '    vec3 room = uLightColor * uExposure;',
    // Broad sheen: tinted for powders, a clear white coat with a little Fresnel for glossy.
    '    float sheen = lobeN(max(dot(nm, hS), 0.0), uPearlB.z);',
    '    float fres = mix(1.0, 0.35 + 0.65 * pow(1.0 - max(dot(nm, v), 0.0), 3.0) + 0.4, isGlossy);',
    '    col += mix(mix(tintN, vec3(1.0), 0.6), vec3(1.0), isGlossy) * room * (mix(0.45, 1.8, isGlossy) * uPearlB.y * sheen * fres * lit);',
    '    float lidMid = smoothstep(0.3, 0.55, m.b) * (1.0 - smoothstep(0.7, 0.95, m.b));',
    '    col *= 1.0 + uPearl * lidMid * lobeN(max(dot(nm, hS), 0.0), 0.5) * shadowA * ridge;',
    '    if (isMetal > 0.5) {',
    '      vec3 nf = nm;',
    '      float ndh = max(dot(nf, hS), 0.0);',
    '      col = mix(col, col * 0.85, 0.3 * lidPaint * edgeW);',
    '      col += tintN * mix(vec3(1.0), tintN, 0.4) * room * ((0.5 * lobeN(ndh, uPearlB.w) + 0.4 * lobeN(ndh, min(2.2 * uPearlB.w, 1.0))) * uPearlB.y * lit);',
    '    }',
    // Wet coat: the colour under it reads a little deeper and richer, and a clear white highlight sits where the lid
    // already catches the light in the camera (the lit side of each fold), like a gloss film over the skin's own shine.
    '    if (isGlossy > 0.5) {',
    '      col = mix(col, col * col / max(lum(col), 1e-3), 0.12 * lidPaint);',
    '      float wet = smoothstep(1.0, 1.1, rel.z) * smoothstep(0.6, 1.0, camL / max(uSkinMeanLum, 1e-3));',
    '      col += room * (0.28 * uPearlB.y * wet * wet * edgeW * smoothstep(0.02, 0.3, lidPaint));',
    '    }',
    '    if (uLidSparkle > 0.5 && uVoroA.w > 0.001) {',
    // Flashes keep a light just above the camera, so they follow the head, not the 0.5 s light estimate.
    '      vec3 hF = normalize(normalize(mix(vec3(0.0, 0.35, 1.0), l, 0.5 * uLightConf)) + v);',
    // 11-17 v7: no uLidOpen here (the pearl stays on a closed lid; the grains are on the lid UV, so they follow it).
    // Along the eye: a little lighter at the inner corner, fading past the outer corner; denser at the lid centre.
    '      vec2 spP = shadowSpan(vUv);',
    '      float latW = mix(0.75, 1.0, smoothstep(-0.05, 0.3, spP.x)) * (1.0 + 0.35 * smoothstep(0.7, 1.0, spP.x)) * (1.0 - smoothstep(1.2, 1.35, spP.x));',
    '      float cxP = (spP.x - 0.5) / 0.28; float cyP = (spP.y - 0.13) / 0.12;',
    '      float centerW = exp(-cxP * cxP - cyP * cyP);',
    '      float pw = mix(0.55, 1.0, lidPearlFade(m.b)) * shadeW * edgeW * uShadowFlake * latW * (1.0 + 0.8 * centerW * uVoroD.w);',
    '      vec2 axP = lidAxisAt(vUv);',
    '      vec3 Tp = normalize(vec3(axP, 0.0) - nm * dot(vec3(axP, 0.0), nm)); vec3 Bp = cross(nm, Tp);',
    '      vec4 pr = lidVoroPearl(vUv, nm, Tp, Bp, hF);',
    '      if (uVoroD.x > 0.001) pr += uVoroD.x * lidMicroDust(vUv, nm, Tp, Bp, hF);',
    '      if (uVoroD.z > 0.5) pr += lidHexFlake(vUv, nm, Tp, Bp, hF) * smoothstep(-0.02, 0.06, spP.y);',
    // Grains in a pearl colour (the shade lifted toward white; metallic keeps its hue), lifting the colour under them.
    // 11-19 v9: glitter flakes (fill 1) carry the product colour (15% toward white), shimmer keeps its pearl (45%).
    '      vec3 pearlTint = mix(mix(tintN, vec3(1.0), mix(0.45, 0.15, uVoroB.x)), tintN, isMetal);',
    '      float bodyP = pr.w * pw * mix(0.6, 1.0, ridge);',
    '      col = mix(col, col * mix(vec3(1.0), 1.2 * pearlTint, 0.5), clamp(0.5 * bodyP, 0.0, 1.0));',
    '      col *= 1.0 + uVoroC.x * bodyP;',
    '      col += pearlTint * room * (uVoroC.y * pr.rgb * ridge * pw);',
    // Lid-centre reflection: a broad lobe on the micro normal over the middle of the lid, so the bright spot slides as
    // the head turns (the reference's glowing centre).
    '      col += pearlTint * room * (uVoroD.w * 0.45 * centerW * lobeN(max(dot(nm, hS), 0.0), 0.45) * lit * latW);',
    '    }',
    '  }',
    // Inner-corner pearl: a light pearl over the shadow, with its own soft sheen.
    '  if (innerA > 0.002) col = mix(col, powder(cam, uInnerAlbedo), innerA) + uInnerAlbedo * uLightColor * powderSheen(n, l, v, 0.3) * innerA;',
    // Liner: one flat opaque ink over everything under it (eyeshadow included). Product color under the room
    // light only: no camera shading, sheen, highlight or texture. Mascara stays a camera-shaded pigment.
    // 11-16: the ink follows a share (uLinerShade) of the camera shading, so a liner in the lid's shade is a little darker.
    // Video look toneMap: pull ink brightness toward this pixel vs face-mean (cheap local tone match; 0 = off).
    '  if (linerA > 0.002) {',
    '    vec3 ink = uLinerAlbedo * uLightColor * uExposure * mix(1.0, clamp(lum(cam) / max(uSkinMeanLum, 1e-3), 0.7, 1.1), uLinerShade);',
    '    if (uLookToneMap > 0.001) ink *= mix(1.0, clamp(lum(cam) / max(uSkinMeanLum, 1e-3), 0.55, 1.35), uLookToneMap);',
    '    col = mix(col, ink, linerA);',
    '  }',
    // Brow, as a real product leaves it (no generated strands, no flat cover): 1) pencil/powder, a
    // translucent film over skin and hair inside the feathered brow shape, never brighter than the camera;
    // 2) brow mascara, only on hairs (darker than the bare skin just outside the brow): the camera
    // brightness keeps each hair, the chromaticity moves to the product's, and a dark hair lifts a little
    // toward a lighter shade. Hex unchanged (1-1).
    // 11-17: bangs that cross the brow mask are dark too, so they used to take the brow tint and float on the hair.
    // Face-skin (when the segmenter is on) or a dense dark neighbourhood (bang sheet) cuts that paint; sparse brow hairs stay.
    '  if (browA > 0.002 || browZone * uBrowCov > 0.002) {',
    '    float camL = lum(cam);',
    '    vec2 bpx = suv / uTexel;',
    '    float selB = step(distance(bpx, 0.5 * (uBrowHead[1] + uBrowTail[1]) / uTexel), distance(bpx, 0.5 * (uBrowHead[0] + uBrowTail[0]) / uTexel));',
    '    float sBelow = 0.0; float sAbove = 0.0;',
    '    sBelow += lum(toLin(texture2D(uVideo, mix(uBrowSkin[0], uBrowSkin[6], selB)).rgb));',
    '    sBelow += lum(toLin(texture2D(uVideo, mix(uBrowSkin[1], uBrowSkin[7], selB)).rgb));',
    '    sBelow += lum(toLin(texture2D(uVideo, mix(uBrowSkin[2], uBrowSkin[8], selB)).rgb));',
    '    sAbove += lum(toLin(texture2D(uVideo, mix(uBrowSkin[3], uBrowSkin[9], selB)).rgb));',
    '    sAbove += lum(toLin(texture2D(uVideo, mix(uBrowSkin[4], uBrowSkin[10], selB)).rgb));',
    '    sAbove += lum(toLin(texture2D(uVideo, mix(uBrowSkin[5], uBrowSkin[11], selB)).rgb));',
    '    float skinRef = max(max(sBelow, sAbove) / 3.0, 1e-3);',
    // 11-17 v3 (render on the bare face: the whole brow shape filled, = the sticker). The old hair test compared each pixel with
    // the forehead skin; the skin inside a brow is 10-20% darker than the forehead, so the skin between hairs counted as hair.
    // Now a hair is a pixel darker than the LOCAL skin (black top-hat, as hair-removal filters do): the brightest of 8 taps half
    // a brow height away is the skin there, the darkest is the brow's darkest hair. The hair weight is normalised by that darkest
    // hair, so a sparse grey brow and a dense black one both reach full colour on their hairs, and bare skin gets none.
    '    vec2 hr = uTexel * max(3.0, 0.5 * uBrowHpx);',
    '    float lmax = camL; float lmin = camL; float hl;',
    '    hl = lum(toLin(texture2D(uVideo, suv + vec2(hr.x, 0.0)).rgb)); lmax = max(lmax, hl); lmin = min(lmin, hl);',
    '    hl = lum(toLin(texture2D(uVideo, suv - vec2(hr.x, 0.0)).rgb)); lmax = max(lmax, hl); lmin = min(lmin, hl);',
    '    hl = lum(toLin(texture2D(uVideo, suv + vec2(0.0, hr.y)).rgb)); lmax = max(lmax, hl); lmin = min(lmin, hl);',
    '    hl = lum(toLin(texture2D(uVideo, suv - vec2(0.0, hr.y)).rgb)); lmax = max(lmax, hl); lmin = min(lmin, hl);',
    '    hl = lum(toLin(texture2D(uVideo, suv + 0.7 * hr).rgb)); lmax = max(lmax, hl); lmin = min(lmin, hl);',
    '    hl = lum(toLin(texture2D(uVideo, suv - 0.7 * hr).rgb)); lmax = max(lmax, hl); lmin = min(lmin, hl);',
    '    hl = lum(toLin(texture2D(uVideo, suv + 0.7 * vec2(hr.x, -hr.y)).rgb)); lmax = max(lmax, hl); lmin = min(lmin, hl);',
    '    hl = lum(toLin(texture2D(uVideo, suv + 0.7 * vec2(-hr.x, hr.y)).rgb)); lmax = max(lmax, hl); lmin = min(lmin, hl);',
    // Dense brows: all taps can be hair, so the local skin never drops below most of the bare skin outside the brow.
    '    float localSkin = max(min(lmax, 1.3 * skinRef), uBrowSkinFloor * skinRef);',
    '    float hairD = clamp(1.0 - camL / localSkin, 0.0, 1.0);',
    '    float darkest = clamp(1.0 - lmin / localSkin, 0.0, 1.0);',
    '    float hairW = smoothstep(uBrowHairEdge, uBrowHairEdge + max(0.15, darkest), hairD)',
    '      * (1.0 - smoothstep(0.9, 1.05, camL / max(uSkinMeanLum, 1e-3)));',
    // Along the brow (0 head, 1 tail): the head comes in softly, the tail thins out; each region keeps its own fade.
    '    vec2 hP = mix(uBrowHead[0], uBrowHead[1], selB) / uTexel; vec2 tP = mix(uBrowTail[0], uBrowTail[1], selB) / uTexel;',
    '    float bu = dot(bpx - hP, tP - hP) / max(dot(tP - hP, tP - hP), 1.0);',
    '    float region = mix(uBrowHeadSoft, 1.0, smoothstep(-0.08, 0.25, bu)) * (1.0 - uBrowTailFade * smoothstep(0.8, 1.1, bu));',
    // 11-17 fringe guard. The selfie segmenter calls the brows face skin and the fringe locks over them hair (render of the
    // user's bare face). A pixel loses the brow colour only if it is hair AND hair also lies one brow height above it (a lock
    // that comes down from the forehead), so a dense brow that the mask might call hair keeps its colour (skin above it).
    '    if (uBrowFringeOn > 0.0) {',
    '      vec2 bAx = normalize(tP - hP + vec2(1e-3, 0.0));',
    '      vec2 bUp = vec2(bAx.y, -bAx.x); if (bUp.y > 0.0) bUp = -bUp;',
    '      vec2 st = bUp * uBrowHpx * uTexel; vec2 sd = bAx * 0.5 * uBrowHpx * uTexel;',
    '      float hHere = max(texture2D(uFoundSkin, fuv).g, max(texture2D(uFoundSkin, fuv + 0.4 * sd).g, texture2D(uFoundSkin, fuv - 0.4 * sd).g));',
    '      float hUp = max(texture2D(uFoundSkin, fuv + st).g, max(texture2D(uFoundSkin, fuv + st + sd).g, texture2D(uFoundSkin, fuv + st - sd).g));',
    '      region *= 1.0 - uBrowFringeOn * smoothstep(0.25, 0.6, hHere) * smoothstep(0.25, 0.6, hUp);',
    '    }',
    // Hair-aware tint mean: 8 camera taps around, only those darker than the bare skin (also used to spot a bang sheet).
    '    float hs = 0.0; float hn = 0.0;',
    '    vec2 bangHr = uTexel * max(2.0, 0.6 * uBrowSoft);',
    '    hl = lum(toLin(texture2D(uVideo, suv + vec2(bangHr.x, 0.0)).rgb)); hs += hl * step(hl, 0.8 * skinRef); hn += step(hl, 0.8 * skinRef);',
    '    hl = lum(toLin(texture2D(uVideo, suv - vec2(bangHr.x, 0.0)).rgb)); hs += hl * step(hl, 0.8 * skinRef); hn += step(hl, 0.8 * skinRef);',
    '    hl = lum(toLin(texture2D(uVideo, suv + vec2(0.0, bangHr.y)).rgb)); hs += hl * step(hl, 0.8 * skinRef); hn += step(hl, 0.8 * skinRef);',
    '    hl = lum(toLin(texture2D(uVideo, suv - vec2(0.0, bangHr.y)).rgb)); hs += hl * step(hl, 0.8 * skinRef); hn += step(hl, 0.8 * skinRef);',
    '    hl = lum(toLin(texture2D(uVideo, suv + bangHr).rgb)); hs += hl * step(hl, 0.8 * skinRef); hn += step(hl, 0.8 * skinRef);',
    '    hl = lum(toLin(texture2D(uVideo, suv - bangHr).rgb)); hs += hl * step(hl, 0.8 * skinRef); hn += step(hl, 0.8 * skinRef);',
    '    hl = lum(toLin(texture2D(uVideo, suv + vec2(bangHr.x, -bangHr.y)).rgb)); hs += hl * step(hl, 0.8 * skinRef); hn += step(hl, 0.8 * skinRef);',
    '    hl = lum(toLin(texture2D(uVideo, suv + vec2(-bangHr.x, bangHr.y)).rgb)); hs += hl * step(hl, 0.8 * skinRef); hn += step(hl, 0.8 * skinRef);',
    // Bang sheet (many dark neighbours) or a thin strand that continues up into the forehead hair.
    '    vec2 bangStep = mix(uBrowUp[0], uBrowUp[1], selB);',
    '    float bangCont = 0.0;',
    '    bangCont += step(lum(toLin(texture2D(uVideo, suv + bangStep * 0.35).rgb)), 0.85 * skinRef);',
    '    bangCont += step(lum(toLin(texture2D(uVideo, suv + bangStep * 0.7).rgb)), 0.85 * skinRef);',
    '    bangCont += step(lum(toLin(texture2D(uVideo, suv + bangStep * 1.15).rgb)), 0.85 * skinRef);',
    '    bangCont += step(lum(toLin(texture2D(uVideo, suv + bangStep * 1.7).rgb)), 0.85 * skinRef);',
    '    float strandCut = smoothstep(1.0, 2.8, bangCont) * hairW;',
    '    float denseCut = 0.95 * smoothstep(0.5, 0.9, hn / 8.0);',
    '    float skinG = uFoundSkinOn > 0.5 ? smoothstep(uBrowBang.x, uBrowBang.y, texture2D(uFoundSkin, fuv).r) : 1.0;',
    '    float underHair = skinG * (1.0 - max(denseCut, 0.9 * strandCut));',
    '    region *= underHair;',
    // The pencil film fills only the gaps of the drawn shape, mostly on hairs; bare skin keeps a faint trace (no flat shape).
    '    col = mix(col, powder(cam, uBrowAlbedo), browA * uBrowPowder * region * mix(0.3, 1.0, hairW));',
    // Hair tint: product chroma; each hair keeps its light relative to the brow's mean hair (grain), around the product's own
    // brightness, so a black hair turns light brown and a grey one deeper. Coverage on hairs is full early (no grey leftovers).
    '    float hairMeanL = mix(lmin, localSkin, 0.4);',
    '    float grain = clamp(camL / max(hairMeanL, 1e-4), 0.55, 1.6);',
    '    float prodL = lum(uBrowAlbedo * uLightColor * uExposure) * clamp(localSkin / max(uSkinMeanLum, 1e-3), 0.3, 1.2) * uBrowHairDepth;',
    '    float newL = mix(camL, prodL * grain, uBrowShift);',
    '    vec3 hairCol = uBrowAlbedo * uLightColor / max(lum(uBrowAlbedo * uLightColor), 1e-4) * newL;',
    '    col = mix(col, hairCol, smoothstep(0.0, 0.75, uBrowCov) * hairW * browZone * region);',
    '  }',
    '  if (mascaraA > 0.002) {',
    '    vec3 lashCol = layer(cam, uMascaraAlbedo, uSkinMeanLum, 1.0);',
    '    if (uLookToneMap > 0.001) lashCol *= mix(1.0, clamp(lum(cam) / max(uSkinMeanLum, 1e-3), 0.55, 1.35), uLookToneMap);',
    '    col = mix(col, lashCol, mascaraA);',
    '  }',
    // 11-16 glint: the room light along the curl of each strand (R of the brow canvas); follows the light, so a dark room dims it.
    '  if (mascaraA > 0.002 && uLashGloss > 0.0) col += uLightColor * uExposure * uLightStrength * lashGlintAt(suv) * uLashGloss * mascaraA;',
    // 11-16: the person's own lashes. Near the drawn lash line only, a pixel darker than the bare skin takes the mascara
    // (the same layer as the strands), so the real hairs carry the product and the drawn strands only add length and curl.
    '  if (uLashBand > 0.0 && uEyeRect.x > -1.0) {',
    '    float ownL = lum(cam);',
    '    float ownHair = smoothstep(0.10, 0.45, 1.0 - ownL / max(uSkinMeanLum, 1e-3)) * smoothstep(0.03, 0.2, eyeC.g);',
    '    vec3 ownOv = toLin(hardLight(toSrgb(layer(cam, uMascaraAlbedo, uSkinMeanLum, 1.0)), toSrgb(col))) * 0.85;',
    '    col = mix(col, ownOv, ownHair * uMascaraCov * 0.7);',
    '  }',
    '  if (lipM > 0.002) {',
    '    float core = smoothstep(0.5, 0.95, lipM);',
    '    float meanL = mix(max(uLipMeanLum, 1e-3), max(uSkinMeanLum, 1e-3), skinRefW);',
    '    float camL = max(lum(cam), 1e-4);',
    '    float hpAbs = camL - lN;',
    // Layering (AR_SPEC 6-5-3): camera = light × shading × bare-lip color. The lipstick only changes the
    // lip color, so multiply the camera pixel by (layered / bare) reflectance. Wrinkles, upper-lip
    // shade, lower-lip volume, light color, noise and blur all come from the real camera pixel.
    '    vec3 refCol = mix(uLipColor, uSkinColor, skinRefW);',
    '    vec3 rLip = max(refCol / max(uLightColor * uExposure, vec3(1e-3)), vec3(1e-3));',
    // Per-pixel bare lip: the mean lip reflectance with this pixel's own chromaticity. A redder upper
    // lip and a paler lower lip are both covered by the pigment, so the result is one lipstick color
    // (shaded by the camera) instead of the bare-lip color difference multiplied up.
    // Color direction from the 5-pixel mean: a single pixel's color noise, divided out here, came back
    // multiplied by the product/bare ratio.
    '    vec3 chromPx = camN / max(lum(camN), 1e-4);',
    '    vec3 chromLip = refCol / max(lum(refCol), 1e-4);',
    '    vec3 rPx = max(rLip * clamp(chromPx / max(chromLip, vec3(1e-3)), 0.25, 4.0), vec3(1e-3));',
    // Real lipstick sits unevenly: matte pigment collects in creases, gloss thins on ridges.
    '    float creaseW = clamp((wideL - camL) / (0.15 * meanL), -1.0, 1.0);',
    '    float smoothT = 1.0 - uLipRough;',
    '    float uneven = 1.0 + uCreaseCover * (max(creaseW, 0.0) * (1.0 - smoothT) - max(-creaseW, 0.0) * smoothT);',
    '    float cov = clamp(lipM * uLipCov * uneven, 0.0, 1.0);',
    '    if (uLookLip.x > 0.001) cov *= mix(1.0 - uLookLip.x, 1.0, mouthZone(suv * uViewport).y);',
    // The shine has its own cover: a lip oil / balm tints only 10..20% but its gloss covers the whole lip. Every other finish
    // sends the same value for both, so nothing else changes.
    '    float glossCov = clamp(lipM * uLipGlossCov * uneven, 0.0, 1.0);',
    // Coverage moves the bare lip toward the product color. A translucent film tints only the remaining
    // uncovered bare-lip contribution: filtering the already-covered pigment a second time pushed its
    // chroma beyond the chosen color. Hue-only filtering avoids applying the dye brightness twice.
    '    vec3 paint = mix(rPx, uLipAlbedo, cov);',
    '    vec3 filt = clamp(uLipAlbedo / uPaperWhite, 0.0, 1.0);',
    '    vec3 mixCol = paint + rPx * (filt / max(lum(filt), 1e-3) - vec3(1.0)) * (cov * uLipTranslucent * (1.0 - cov));',
    // Light and shade come only from the camera and the light-driven lip form; no lightness or chroma
    // fixed by UV position (that drew the upper lip dark and the lower centre light whatever the light).
    '    vec3 ratio = clamp(mixCol / rPx, 0.0, uRatioMax);',
    // Chip hex is an estimate and often brighter than the real bullet: never lift the lip past bare × cap.
    '    float lumGain = dot(ratio * rPx, vec3(0.2126, 0.7152, 0.0722)) / max(lum(rPx), 1e-4);',
    // Pigment that covers the lip may lighten it (B1, 10-25: the cap left a thin film over dark lips);
    // the cap holds only for the uncovered, see-through share.
    '    float gainCap = mix(uRatioMax, uLumGainMax, uLipTranslucent * (1.0 - cov));',
    '    float gainScale = min(1.0, gainCap / max(lumGain, 1e-4));',
    '    ratio *= gainScale;',
    // Camera highlights are surface reflection, not lip color: take them out of the ratio, then keep
    // them by texture (matte dulls them, gloss keeps them). With no paint (cov 0) the pixel is unchanged.
    // Only real reflections: a desaturated peak over the local 3px mean (creases and ridges, kept by
    // every finish as surface detail), or a wide one far above the lip mean: the bare lip's wet shine,
    // which a matte pigment covers and a gloss keeps, so it counts by smoothness. A broadly brighter
    // (paler or lit) lower lip is diffuse shading, kept under the paint (device 10-25 white film).
    '    float hl = max(min(hlCap, max(hlPeak, hlWide * smoothT)), hlSpark * uHlSparkle) * core;',
    '    vec3 camDiffuse = cam * (1.0 - hl / camL);',
    // Texture detail: matte fills creases a little (pulls toward the local mean), gloss keeps them.
    '    float fill = 1.0 + (lN / camL - 1.0) * (1.0 - uLipDetailGain) * cov;',
    // Where pigment covers (coverage, every finish: the film's color is already mixed in mixCol) only
    // the camera's brightness (light, shade, creases) carries over. Per-channel ratios there multiplied
    // the camera's color noise (yellow-green speckle on a dark red lip under a nude, 10-25); the
    // uncovered share keeps the camera's own color.
    '    float opaqueW = cov * (1.0 - uLipTranslucent);',
    '    vec3 lumOnly = mixCol * gainScale * (lum(camDiffuse) / max(lum(rPx), 1e-4));',
    '    vec3 layered = mix(camDiffuse * ratio, lumOnly, cov) * clamp(fill, 0.6, 1.6);',
    // Opaque pigment hides the bare lip's own light/dark patches; the camera mixes those with real
    // shading, so under opaque paint the large-scale brightness swing is compressed (not removed):
    // upper-lip shade and lower-lip volume stay, a pale patch no longer glows through (10-25). Only
    // that low-pass part: the lip mean over 8 points at a share of the lip thickness (lip pixels only,
    // no skin or teeth). Fine creases ride on top untouched (compressing them too left a smooth
    // color sheet on flat selfies, 10-25).
    '    float sl = 0.0, sw = 0.0;',
    '    for (int k = 0; k < 8; k++) {',
    '      float a = float(k) * 0.785398;',
    '      vec2 q = suv + uTexel * uLowPx * vec2(cos(a), sin(a));',
    '      float w = outlineAt(q);',
    '      sl += w * min(lum(toLin(texture2D(uVideo, q).rgb)), uDiffuseCap * meanL); sw += w;',
    '    }',
    '    float sLow = sw > 1.0 ? sl / sw : lN;',
    '    float shadeRel = clamp(sLow / meanL, 0.15, 4.0);',
    '    layered *= pow(shadeRel, (uOpaqueShadeGamma - 1.0) * opaqueW);',
    // Skin under the outline is brighter because skin is lighter, not because it is lit more: opaque
    // paint on it takes the lip's base, so the line has no pale rim (sticker look, device 10-25).
    '    float skinW = (1.0 - smoothstep(mix(uSkinRed, uLipRed, 0.25), mix(uSkinRed, uLipRed, 0.75), redN)) * lipEdgeW * uRefine;',
    '    layered *= mix(1.0, min(1.0, meanL / max(uSkinMeanLum, 1e-3)), skinW * opaqueW);',
    // Volume: the paint follows the lip form under the estimated light (Lambert of the form normal
    // relative to the mesh), so it rounds off toward the line instead of a dark band (blurry close-ups
    // carry no camera shading of their own, 10-25). A weak light direction falls back to frontal.
    '    vec3 lV = normalize(mix(vec3(0.0, 0.25, 1.0), l, uLightConf));',
    '    float form = max(dot(lipFormN, lV), 0.0) / max(dot(lipBaseN, lV), 0.2);',
    // SH9: the same ratio with the fitted irradiance; the floor is 0.2 of the irradiance toward the light, as 0.2 above is
    // of a Lambert peak of 1. A weak estimate falls back to the frontal Lambert ratio.
    '    if (uLightModel > 0.5) {',
    '      vec3 lF = normalize(vec3(0.0, 0.25, 1.0));',
    '      float formF = max(dot(lipFormN, lF), 0.0) / max(dot(lipBaseN, lF), 0.2);',
    '      float formSh = max(shE(lipFormN), 0.0) / max(shE(lipBaseN), 0.2 * max(shE(l), 1e-4));',
    '      form = mix(formF, formSh, uLightConf);',
    '    }',
    '    layered *= mix(1.0, clamp(form, 0.35, 1.0), uLipVolume * cov * uFormOn);',
    // Lip-centre highlight: brightness only (the color stays), a gaussian along the mouth axis around the
    // middle of the lips (landmarks 0 and 17), inside the lip body.
    '    float cd = dot(suv * uViewport - uLipCenter.xy, uLipCenter.zw) / max(uCenterHalf, 1.0);',
    '    layered *= 1.0 + uCenterHl * exp(-cd * cd) * smoothstep(0.6, 0.95, lipDepth) * cov * (1.0 - skinRefW);',
    // Contrast match (TUNING.lipSeamMatch): a pixel darker than its reference keeps the bare lip's depth below it in L*; only
    // the extra depth the brighter paint gave it is lifted. Seam (closed mouth, near the inner line): reference = the lips on
    // both sides across the mouth. Open mouth: no seam term (the samples would land on teeth and fill the gap red).
    '    float seamW = 0.0; float seamRefP = 0.0; float seamDepB = 0.0;',
    '    if (uDepthMatch.x + uDepthMatch.y > 0.0) {',
    // Faded out toward the mouth corners (from 70 to 90% of the half mouth width): the corner shadow is real, not paint.
    '      float along = abs(dot(suv * uViewport - uLipCenter.xy, uLipCenter.zw)) / max(uSeamPx.y, 1.0);',
    '      seamW = mouthZone(suv * uViewport).y * (1.0 - uMouthOpen) * (1.0 - smoothstep(0.7, 0.9, along));',
    '      vec2 pp = vec2(-uLipCenter.w, uLipCenter.z) * uSeamPx.x / uViewport;',
    '      float refS = 0.5 * (lum(toLin(texture2D(uVideo, suv + pp).rgb)) + lum(toLin(texture2D(uVideo, suv - pp).rgb)));',
    '      float refB = mix(wideL, max(refS, wideL), seamW);',
    '      float lp0 = max(lum(layered), 1e-5);',
    '      if (camL < refB) {',
    '        float lp = lstar(lp0);',
    // The painted reference = the reference × the paint gain of the lips beside it. Surface: this pixel's gain without its
    // own crease term (fill deepens creases on detail > 1 finishes). Seam: the seam itself is thinly painted (lower lipM), so
    // the gain of a fully covered lip (lipM 1) is used.
    '        float gN = clamp(lum(mix(rPx, uLipAlbedo, clamp(uLipCov, 0.0, 1.0))) / max(lum(rPx), 1e-4), 0.25, uRatioMax);',
    '        float gS = lp0 / (camL * clamp(fill, 0.6, 1.6));',
    '        float refP = refB * mix(gS, max(gS, gN), seamW);',
    '        float extra = (lstar(refP) - lp) - (lstar(refB) - lstar(camL));',
    '        float sW = mix(uDepthMatch.x * cov * core * (1.0 - skinRefW), uDepthMatch.y * clamp(uLipCov, 0.0, 1.0), seamW);',
    '        float lt = lp + sW * max(extra, 0.0);',
    '        seamRefP = refP; seamDepB = lstar(refB) - lstar(camL);',
    '        layered *= ystar(lt) / lp0;',
    '      }',
    '    }',
    // Overlay layer (TUNING.lipOverlay, on): the product colour in Overlay mode in sRGB, Soft Light on dark pixels so a shadow
    // does not get darker. Share × cov, so intensity 0 leaves the lip as it was.
    '    if (uLipOverlay > 0.0) {',
    '      vec3 bs = clamp(toSrgb(layered), 0.0, 1.0); vec3 ps = toSrgb(uLipAlbedo);',
    '      vec3 ovl = mix(2.0 * bs * ps, 1.0 - 2.0 * (1.0 - bs) * (1.0 - ps), step(0.5, bs));',
    '      vec3 slt = mix(bs - (1.0 - 2.0 * ps) * bs * (1.0 - bs), bs + (2.0 * ps - 1.0) * (sqrt(bs) - bs), step(0.5, ps));',
    '      float ovW = clamp((dot(bs, vec3(0.2126, 0.7152, 0.0722)) - 0.18) / 0.25, 0.0, 1.0);',
    '      layered = toLin(mix(bs, mix(slt, ovl, ovW), uLipOverlay * cov));',
    '    }',
    // A light shade on a bright spot must stay that shade, not clip to white: soft knee on the peak
    // channel, whole color scaled (hue kept, light/dark order kept). Real speculars are added below.
    '    float pk = max(layered.r, max(layered.g, layered.b));',
    '    float pkSoft = pk < 0.7 ? pk : 0.7 + 0.3 * (1.0 - exp(-(pk - 0.7) / 0.3));',
    '    layered *= pkSoft / max(pk, 1e-4);',
    // Reflection smoothness: the finish's own, or (a lip oil / balm over a colour lip) the smoother of the two. The colour path above
    // keeps smoothT. Without a care layer uGlossRough = uLipRough, so nothing else changes.
    '    float smooth1 = 1.0 - uGlossRough;',
    '    float keepHl = mix(1.0, mix(uHlKeep.x, uHlKeep.y, smooth1), cov);',
    // Clear coat: GGX on the real mesh normal toward the estimated light, plus glints on lip ridges.
    '    float glint = max(hpAbs - uGlintThreshold * meanL, 0.0) * uLipGlint * smooth1 * smooth1;',
    '    float lightMix = max(uLightConf, uSpecFill);',
    '    float specPbr = ggx(n, l, v, uGlossRough) * max(dot(n, l), 0.0) * uLightStrength * uExposure * uSkinRef * lightMix;',
    '    float peakMask = pow(max(dot(n, normalize(l + v)), 0.0), mix(28.0, 64.0, uGlossRough)) * core;',
    // Broad glow and sheen: the smooth form, or part of the lip's own lines with it (wideDetail).
    // Upper-lip rim, shine only (11-23 finish plan D, user): the form normal tilts up at the upper lip's top line and met the
    // frontal source's half vector there, so gloss and sheen piled into a band along the lip's top edge (phone captures; 5
    // faces: 26 % of a gloss's shine in the top 30 % of the upper lip, 12–17 % if spread evenly). The upward part of that tilt
    // is scaled by MATERIALS rimTilt for the reflection terms only; colour and form shading above keep the full form.
    '    if (uRimTilt < 0.999) {',
    '      vec2 qq = suv * uViewport - uLipCenter.xy; vec2 dn = vec2(-uLipCenter.w, uLipCenter.z); if (dn.y < 0.0) dn = -dn;',
    '      float upW = 1.0 - smoothstep(-2.0, 2.0, dot(qq, dn));',
    '      vec3 dN = lipFormN - lipBaseN; vec3 dD = lipDetailN - lipFormN;',
    '      float kR = mix(1.0, uRimTilt, upW * step(0.0, dN.y));',
    '      lipFormN = normalize(lipBaseN + vec3(dN.x, dN.y * kR, dN.z)); lipDetailN = normalize(lipFormN + dD);',
    '    }',
    '    vec3 lipMidN = uWideDetail > 0.0 ? normalize(mix(lipFormN, lipDetailN, uWideDetail)) : lipFormN;',
    '    float sheen = pow(max(dot(lipMidN, normalize(l + v)), 0.0), mix(4.0, 10.0, smooth1)) * smooth1 * smooth1 * uLipSheen * lightMix * core;',
    // Finish highlight on the lip form: GGX at the finish's roughness, the light's color and strength,
    // capped from a matte's faint sheen to a gloss's near-white streak. Lands where the form faces the
    // half vector: lower-lip centre and upper-lip ridge under frontal light, shifting with the light.
    // A gloss reflects the light source itself, so its peak follows the scene's brightness (skin
    // luminance), not the diffuse light-strength fit (0.06–0.56 on LaPa: the gloss vanished).
    '    float glossCap = mix(uGlossMax.x, uGlossMax.y, smooth1 * smooth1 * smooth1) * mix(0.25, uSkinMeanLum, uGlossShape.z) * uGlossGain;',
    // Two lobes, each the GGX shape at the finish roughness widened by a light size, peak-normalized:
    // the light source's own sharp reflection (a gloss's near-white spot) and the wide glow around it
    // (a satin's sheen). A rough finish makes both broad and alike. One lobe widened for a big light
    // read as satin on gloss (10-25, LaPa next to a real gloss).
    '    vec3 lG = normalize(mix(vec3(0.0, 0.25, 1.0), l, uLightConf * uGlossShape.w));',
    // The sharp reflection sits on the lip's own lines (detail normal); the glow around it on lipMidN.
    // A selfie always has a soft frontal source too (phone screen, the room in front): with a strong
    // side key light no lip normal faces its half vector, but the gloss still catches the front.
    '    vec3 hK = normalize(lG + v), hF = normalize(vec3(0.0, 0.3, 1.0) + v);',
    '    float rS = sqrt(uGlossRough * uGlossRough + uLightSize.x * uLightSize.x);',
    '    float rW = sqrt(uGlossRough * uGlossRough + uLightSize.y * uLightSize.y);',
    '    vec3 mT = vec3(uLipCenter.zw, 0.0);',
    '    float sK = uGlossAniso > 0.0 ? lobeA(lipDetailN, mT, hK, rS, uGlossAniso) : lobeN(max(dot(lipDetailN, hK), 0.0), rS);',
    '    float sF = uGlossAniso > 0.0 ? lobeA(lipDetailN, mT, hF, rS, uGlossAniso) : lobeN(max(dot(lipDetailN, hF), 0.0), rS);',
    '    float wK = uGlossAniso > 0.0 ? lobeA(lipMidN, mT, hK, rW, uGlossAniso) : lobeN(max(dot(lipMidN, hK), 0.0), rW);',
    '    float wF = uGlossAniso > 0.0 ? lobeA(lipMidN, mT, hF, rW, uGlossAniso) : lobeN(max(dot(lipMidN, hF), 0.0), rW);',
    // The source's reflection has a defined edge (a window or panel is a shape, not a blur); the
    // smoother the finish, the crisper that edge.
    '    float edgeLo = mix(0.0, 0.3, smooth1 * smooth1);',
    '    float edgeHi = min(edgeLo + uGlossShape.x, 1.0);',
    '    float sharpK = smoothstep(edgeLo, edgeHi, sK), sharpF = smoothstep(edgeLo, edgeHi, sF);',
        // uSharpW < 1 (a lip oil / balm) lets the broad glow lead and the hot spot soften.
    '    float lobe = max(uSharpW * sharpK + uWideGloss * wK, uFrontGloss * (uSharpW * sharpF + uWideGloss * wF));',
    // Environment reflection (11-10, user reference: a gloss shows the room's light bars as thin horizontal streaks that the lip's
    // vertical lines break into pieces, not one round blob). Reflect the view on the lip form normal and look up a procedural
    // room (two ceiling light bars + a faint one below, so the upper lip gets a little), shifted by the estimated light height.
    // Where the lip's lines (procedural, fixed on the mouth axis) have a crease the reflection is cut. Only smooth finishes
    // (smooth1^3), and only the reflection term: no colour path is touched. glossEnv 0 = the old lobe.
    // 11-10 device: smooth1^3 left half of the round lobe on a gloss (envW ~0.5) and buried the streaks. A gloss (smooth 0.84) now
    // takes the room fully, a sheer (0.68) partly, satin (0.58) and rougher keep the old lobe.
    '    float envW = uEnvGloss.x * smoothstep(0.6, 0.8, smooth1);',
    '    float envPeak = 0.0;',
    '    if (envW > 0.0) {',
    '      vec3 rr = 2.0 * lipFormN.z * lipFormN - v;',
    '      float shiftY = (lG.y - 0.25) * uLightConf * 0.4;',
    '      float soft = uEnvGloss.y;',
    // Bar heights follow the measured reflect.y on the lower lip (about 0 to 0.3 on a frontal face, headless render 11-10), not the room's.
    // 11-10 device (user captures): one wide soft bar read as a broad pale band, not the reference's thin lines. Three thin sharp
    // bars inside that range give stacked thin streaks (several tubes), and the upper lip keeps one faint line.
    '      float b1 = 1.0 - smoothstep(0.035 * (1.0 - soft), 0.035 * (1.0 + soft) + 0.005, abs(rr.y - 0.05 - shiftY));',
    '      float b2 = 0.9 * (1.0 - smoothstep(0.03 * (1.0 - soft), 0.03 * (1.0 + soft) + 0.005, abs(rr.y - 0.16 - shiftY)));',
    '      float b4 = 0.7 * (1.0 - smoothstep(0.025 * (1.0 - soft), 0.025 * (1.0 + soft) + 0.005, abs(rr.y - 0.28 - shiftY)));',
    '      float b3 = 0.35 * (1.0 - smoothstep(0.03 * (1.0 - soft), 0.03 * (1.0 + soft) + 0.005, abs(rr.y + 0.22 - shiftY)));',
    '      float envLobe = max(max(b1, b4), max(b2, b3)) * (1.0 - smoothstep(0.35, 0.8, abs(rr.x)));',
    '      float lc = cd * uEnvGloss.z * 0.5;',
    '      float lineJ = hash(vec2(floor(lc), 3.7));',
    '      float lineT = cos(lc * 6.2832 + lineJ * 4.0) * (0.5 + lineJ);',
    '      float lineFade = smoothstep(0.55, 0.8, lipDepth) * smoothstep(35.0, 60.0, uCenterHalf);',
    '      envLobe *= mix(1.0, smoothstep(-0.7, -0.2, lineT), lineFade * uEnvGloss.w);',
    '      lobe = mix(lobe, envLobe, envW);',
    '      envPeak = envLobe;',
    '    }',
    // Thin streaks cover far less area than the round lobe: their peak is raised with the reflection mix (x3 at envW 1; measured
    // on the headless face: gain 0 -> p99 L 191 / 22 px above 200, gain 2 -> 205 / 553, the old blob 202 / 343).
    '    float formSpec = glossCap * (1.0 + envW * 2.0) * lobe * core * uFormOn * mix(1.0, exp(-cd * cd), uGlossShape.y);',
    // Finish scale on the form highlight (MATERIALS glossScale, 1 = as before; a matte's broad lobe lifted 45 % of the lip).
    '    formSpec *= uGlossScale;',
    '    float camSpec = hl / max(meanL, 1e-3);',
    '    formSpec *= 1.0 + uGlossFlat * (1.0 - smoothstep(0.02, 0.12, camSpec)) * smooth1 * smooth1;',
    '    float cav = 1.0;',
    '    if (uGlossCavity > 0.0) { cav = pow(clamp(camL / max(wideL, 1e-4), 0.3, 2.0), uGlossCavity); formSpec *= cav; sheen *= cav; }',
    // Matte specular mask (TUNING.matteSpecMask): local luminance contrast of the camera lip -> reflection strength. + = darker than its 3 px
    // surround (a wrinkle): 0; - = brighter (a ridge): up to 1 + k.y. Multiplies every reflection term, only for roughness > 0.8.
    '    float matteG = uMatteSpec.x > 0.0 ? smoothstep(0.8, 0.9, uLipRough) : 0.0;',
    '    float faceF = matteG > 0.0 ? lobeN(max(dot(lipFormN, normalize(vec3(0.0, 0.3, 1.0) + v)), 0.0), 0.9) : 0.0;',
    '    float matteW = uMatteSpec.x > 0.0 ? smoothstep(0.8, 0.9, uLipRough) * core * (1.0 - skinRefW) : 0.0;',
    '    float crease = clamp((wideL - camL) / (uMatteSpec.z * meanL), -1.0, 1.0);',
    '    float specMask = mix(1.0, 1.0 - smoothstep(0.0, 1.0, crease) + uMatteSpec.y * smoothstep(0.0, 1.0, -crease), matteW);',
    '    formSpec *= specMask; sheen *= specMask;',
    '    float spec = (min(specPbr * uLipSpec * peakMask, uLipSpecMax) * (1.0 - uFormOn) + min(glint, 0.05) * specMask + sheen) * glossCov;',
    // Soft knee for a lip oil / balm (11-10, user: soft and natural): the added shine saturates smoothly (k (1 - exp(-x / k))) instead of
    // clipping to white. uGlossKnee 0 = off (every other finish).
    '    if (uGlossKnee > 0.0) spec = uGlossKnee * (1.0 - exp(-spec / uGlossKnee));',
    '    float formAdd = formSpec * glossCov;',
    '    if (uLookLip.y > 0.001) {',
    '      vec2 q = suv * uViewport - uLookLipLower.xy;',
    '      vec2 down = vec2(-uLipCenter.w, uLipCenter.z); if (down.y < 0.0) down = -down;',
    '      vec2 local = vec2(dot(q, uLipCenter.zw), dot(q, down)) / max(uLookLipLower.zw, vec2(1.0));',
    '      float lowerPeak = exp(-2.0 * dot(local, local));',
    '      float wetBand = exp(-1.5 * local.x * local.x - 30.0 * (local.y + 0.3) * (local.y + 0.3));',
    '      float ridges = 0.5 + 0.5 * sin(local.x * 31.0 + sin(local.x * 13.0) * 0.8 + lipDG.x * 5.0);',
    '      float surfaceBreak = smoothstep(0.35, 0.8, ridges) * (0.4 + 0.6 * smoothstep(0.01, 0.08, abs(lipDG.x)));',
    '      formAdd = formAdd * (1.0 + 0.25 * uLookLip.y * lowerPeak) + 0.65 * uLookLip.y * wetBand * surfaceBreak * glossCov * core;',
    '    }',
    '    if (uGlossKnee > 0.0) formAdd = uGlossKnee * (1.0 - exp(-formAdd / uGlossKnee));',
    // Video look lip only (12-01, user: the lower-lip shine read as white dots laid on the lip). The added shine saturates softly
    // (knee 0.42) instead of running to white, and where the camera already shows a highlight (camSpec) less is added, so the
    // real gloss and the shader's are not stacked. Headless phone-size lips: brightest added shine 11.4 -> 8.6 (Karina look),
    // 10.3 -> 6.9 (Sullyoon). Product lips (uLookLip.y 0) are unchanged.
    '    if (uLookLip.y > 0.001) { formAdd = 0.42 * (1.0 - exp(-formAdd / 0.42)); spec = 0.42 * (1.0 - exp(-spec / 0.42)); float camHot = smoothstep(0.04, 0.16, camSpec); formAdd *= 1.0 - 0.6 * camHot; spec *= 1.0 - 0.5 * camHot; }',
    // Shine colour: the product colour for every finish (uLipSheenK 1). A lip oil / balm sends tint × 0.5, so a packaging-colour
    // chip (blue, yellow) never colours its reflection and a tinted one only a little (11-10 headless: a blue chip turned the shine lilac).
    // The wet shine of a clear product is the lip's own colour made brighter (a clear gloss deepens a lip, it does not whiten it).
    '    vec3 bareHue = rPx / max(max(rPx.r, max(rPx.g, rPx.b)), 1e-3);',
    '    vec3 specTint = mix(bareHue, mix(uLipAlbedo, vec3(1.0), 0.16), uLipSheenK);',
    // Gloss is the color brightened toward the light: a clear coat (glossy) reflects the light's own
    // color, a pigmented satin or cream sheen stays the product color (no white band on satin lips).
    '    vec3 hue = mix(bareHue, uLipAlbedo / max(max(uLipAlbedo.r, max(uLipAlbedo.g, uLipAlbedo.b)), 1e-3), uLipSheenK);',
    // The reflection's whiteness follows the room's bars when they replace the round lobe (they sit where the old lobe is faint).
    '    float peakness = mix(max(sharpK, sharpF), envPeak, envW);',
    '    vec3 sheenCol = mix(uLightColor, vec3(1.0), uGlossTone.y) * mix(hue, vec3(1.0), smooth1 * smooth1 * smooth1 * mix(uGlossTone.x, 1.0, peakness));',
    '    float fl = uLipFlake * flake(vUv, n, l, v) * uLightStrength * core * cav;',
    // Video look: colour blend of the look's lip hue at the layered brightness (creases and shading stay), inner lip only.
    '    if (uLookLipColor > 0.001) layered = mix(layered, uLipAlbedo / max(lum(uLipAlbedo), 1e-4) * lum(layered), uLookLipColor * core);',
    '    if (uLookToneMap > 0.001) layered *= mix(1.0, clamp(lum(cam) / max(uSkinMeanLum, 1e-3), 0.55, 1.35), uLookToneMap * core);',
    '    vec3 colPre = col;',
    '    col += layered + vec3(hl * keepHl * specMask) - cam + specTint * spec + vec3(fl) * lipM;',
    // The matte's own soft powder reflection (its sharp lobes are ~0): where the lip form faces the front light, the paint colour half-desaturated,
    // shaped by the same mask (none in wrinkles).
    '    if (matteW > 0.0) col += mix(layered, vec3(lum(layered)), 0.5) * (uMatteSpec.x * matteW * cov * faceF * specMask);',
    '    col += sheenCol * formAdd * mix(vec3(1.0), vec3(1.0) - clamp(col, 0.0, 1.0), uGlossTone.z);',
    // Seam, after the shine: the lips beside the seam also get the gloss the cavity term keeps out of the gap, so the gap read
    // deeper again on cream / satin / gloss. Their shine is this pixel's before the cavity cut; the gap keeps the bare depth below
    // that (it is not lit, only not deeper than on the bare lip).
    '    if (seamW > 0.0 && seamRefP > 0.0) {',
    // The seam is thinly painted (core, glossCov low), so its own shine is scaled back up to a fully covered lip's.
    '      float glossN = (lum(sheenCol) * formAdd + lum(specTint) * spec) / max(cav * max(core, 0.1) * glossCov / max(uLipGlossCov, 1e-3), 0.05);',
    '      float cur = lstar(max(lum(col), 1e-5));',
    // The matte's powder reflection on the lips beside the seam (the seam itself gets none: matteW ~ 0 there) counts in the target too.
    '      float tgt = lstar(seamRefP * (1.0 + uMatteSpec.x * matteG * faceF) + glossN) - seamDepB;',
    '      if (cur < tgt) col *= ystar(mix(cur, tgt, seamW * uDepthMatch.y * clamp(uLipCov, 0.0, 1.0))) / max(lum(col), 1e-5);',
    '    }',
    '    col = colPre + uLipOpacity * (col - colPre);',
    '  }',
    '  gl_FragColor = vec4(toSrgb(col), 1.0);',
    '}',
  ].join(NL);

  function uploadEyeLayer(gl, canvas, size) {
    // The canvas pixels follow the current landmarks. Reuse only the texture storage.
    if (lookMode && size.width === canvas.width && size.height === canvas.height) {
      gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, gl.RGBA, gl.UNSIGNED_BYTE, canvas);
      return;
    }
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, canvas);
    size.width = canvas.width; size.height = canvas.height;
  }
  function createGLRenderer() {
    const opts = { alpha: false, antialias: false, premultipliedAlpha: false, depth: true };
    let gl = glCanvas.getContext('webgl2', opts);
    const version = gl ? 'webgl2' : 'webgl';
    if (!gl) gl = glCanvas.getContext('webgl', opts);
    if (!gl) return null;
    function shader(type, src) {
      const s = gl.createShader(type);
      gl.shaderSource(s, src);
      gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s) || 'shader');
      return s;
    }
    function program(vs, fs, uniforms) {
      const p = gl.createProgram();
      gl.attachShader(p, shader(gl.VERTEX_SHADER, vs));
      gl.attachShader(p, shader(gl.FRAGMENT_SHADER, fs));
      gl.linkProgram(p);
      if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p) || 'link');
      const u = {};
      for (const n of uniforms) u[n] = gl.getUniformLocation(p, n);
      return { p, u };
    }
    const bg = program(BG_VERT, BG_FRAG, ['uVideo']);
    const MESH_UNIFORMS = ['uVideo', 'uMask', 'uViewport', 'uLightColor', 'uLightDir', 'uLightSH', 'uLightModel',
      'uLightStrength', 'uLightConf', 'uExposure', 'uLipMeanLum', 'uSkinMeanLum', 'uLipAlbedo', 'uLipCov', 'uLipGlossCov', 'uLipSheenK',
      'uLipRough', 'uLipSpec', 'uLipFlake', 'uLipOn', 'uBlushAlbedo', 'uBlushCov', 'uBlushDyn', 'uBlushE0', 'uBlushR0', 'uBlushE1', 'uBlushR1', 'uBlushInner', 'uBlushNose', 'uBlushNoseA', 'uPearl', 'uShadowAlbedo', 'uShadowCov',
      'uShadowFlake', 'uShadowFlakeScale', 'uShadowFlakeDensity', 'uShadowSpec',
      'uLidSparkle', 'uLidGlitter', 'uLidGrainRad', 'uLidMinGrainPx', 'uLidOpen', 'uLidGlitterPower', 'uLidGlitterGain', 'uLidGlitterBase',
      'uLidShimmerBase', 'uLidSheen', 'uSpecMax', 'uFlakeDensity', 'uFlakeScale', 'uTexel', 'uLipRed', 'uSkinRed', 'uRefine', 'uLipDetailGain',
      'uLipGlint', 'uGlintThreshold', 'uDiffuseCap', 'uSkinRef',
      'uLipTranslucent', 'uMaskBias',
      'uSpecFill', 'uLipColor', 'uPaperWhite', 'uRatioMax', 'uLipSpecMax', 'uHlKeep',
      'uLumGainMax', 'uCreaseCover', 'uLipSheen', 'uMatteSpec', 'uDepthMatch', 'uSeamPx', 'uLipOpacity', 'uLipOverlay',
      'uOutline', 'uOutlineRect', 'uOutlineSoft', 'uLipFeather', 'uForm', 'uFormStep', 'uFormTilt', 'uLowPx', 'uLipVolume', 'uFormOn', 'uGlossMax', 'uLightSize', 'uWideGloss', 'uMouthN', 'uGlossGain', 'uFrontGloss', 'uGlossFlat', 'uGlossScale', 'uRimTilt', 'uGlossShape', 'uGlossTone', 'uEnvGloss', 'uGlossRough', 'uGlossKnee', 'uSharpW',
      'uHlLocal', 'uHlSat', 'uHlBlown', 'uOpaqueShadeGamma', 'uLipFill', 'uLipDetail', 'uDetailNoise', 'uHlSparkle', 'uWideDetail', 'uGlossAniso', 'uGlossCavity', 'uInner', 'uTeethReach', 'uTeethRed', 'uTeethBright', 'uTeethFirm', 'uTeethOn', 'uMouthOpen',
      'uTeethGuard', 'uTeethSat', 'uTeethDark',
      'uShadow2Albedo', 'uShadow2Cov', 'uInnerAlbedo', 'uInnerCov', 'uMask3',
      'uShadowZoned', 'uShadowLift', 'uShadowMetal', 'uShadowInnerSheer', 'uShadowEye0', 'uShadowEye1', 'uShadowUp', 'uPearlA', 'uPearlB', 'uPearlC', 'uPearlD', 'uLidAxis', 'uVoroA', 'uVoroB', 'uVoroC', 'uVoroEdge', 'uVoroD', 'uHlAreas', 'uHlLegacy', 'uSkinColor',
      'uLipCenter', 'uCenterHalf', 'uCenterHl', 'uMask2', 'uHlAlbedo', 'uHlCov', 'uHlFlake', 'uHlNat', 'uHlLift', 'uHlGloss', 'uHlHead', 'uHlRel', 'uHlSkin', 'uHlSkinOn', 'uHlGlintScale', 'uHlGlintDensity', 'uContourAlbedo', 'uContourCov', 'uVolume', 'uVolLight', 'uFaceRough', 'uFaceSheen', 'uEyeHole', 'uCap', 'uCapFade', 'uPowderTint', 'uJawFloor', 'uContourDebug', 'uJawCap', 'uJawCullOn', 'uJawYaw',
      'uEye', 'uBrowTex', 'uEyeRect', 'uLinerAlbedo', 'uLinerCov', 'uLinerAA', 'uLinerSoft', 'uMascaraAlbedo', 'uMascaraCov', 'uEyeSoft', 'uLashBand', 'uLinerShade', 'uLashGloss', 'uBrowHairDepth', 'uBrowShift', 'uLashCore', 'uBrowHpx', 'uBrowSkinFloor', 'uBrowHairEdge', 'uBrowHeadSoft', 'uBrowTailFade', 'uBrowZoneSoft', 'uBrowFringeOn',
      'uFoundAlbedo', 'uFoundCov', 'uFoundOpaque', 'uFoundShadeMax', 'uFoundHair', 'uFoundTone', 'uFoundSkin', 'uFoundSkinOn', 'uSegWarp', 'uFoundFloor', 'uFoundLowerV', 'uOccOn', 'uOccGate', 'uBrowAlbedo', 'uBrowCov', 'uBrowPowder', 'uBrowLift', 'uBrowSoft', 'uBrowBang', 'uBrowSkin', 'uBrowHead', 'uBrowTail', 'uBrowUp', 'uMask2Prev', 'uContourMix',
      'uBlushSoft', 'uSkinTint', 'uSkinTone', 'uSkinClean', 'uHlGlow', 'uSkinWide', 'uLookLip', 'uLookLipLower',
      'uSkinEven', 'uBlushColor', 'uLookLipColor', 'uLookToneMap'];
    // The cross-fade needs a 9th fragment texture unit (the spec minimum is 8; phones report 16). If the variant does not compile or
    // link the plain program is used and the shading changes in stepped repaints instead: never a black screen.
    let mesh = null, xfadeOn = false;
    if (TUNING.shadePersonalize && gl.getParameter(gl.MAX_TEXTURE_IMAGE_UNITS) >= 9) {
      try { mesh = program(MESH_VERT, '#define XFADE' + NL + MESH_FRAG, MESH_UNIFORMS); xfadeOn = true; } catch (e) { mesh = null; }
    }
    if (!mesh) mesh = program(MESH_VERT, MESH_FRAG, MESH_UNIFORMS);
    const bgPos = gl.getAttribLocation(bg.p, 'aPos');
    const aPos = gl.getAttribLocation(mesh.p, 'aPos');
    const aUv = gl.getAttribLocation(mesh.p, 'aUv');
    const aNormal = gl.getAttribLocation(mesh.p, 'aNormal');
    const aLidM = gl.getAttribLocation(mesh.p, 'aLidM');
    const aSeg = gl.getAttribLocation(mesh.p, 'aSeg');

    function buffer(target, data, usage) {
      const b = gl.createBuffer();
      gl.bindBuffer(target, b);
      gl.bufferData(target, data, usage);
      return b;
    }
    const quadBuf = buffer(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
    const posBuf = buffer(gl.ARRAY_BUFFER, meshPos, gl.DYNAMIC_DRAW);
    const nrmBuf = buffer(gl.ARRAY_BUFFER, meshNrm, gl.DYNAMIC_DRAW);
    const lidMBuf = buffer(gl.ARRAY_BUFFER, lidMetric, gl.DYNAMIC_DRAW);
    const uvBuf = buffer(gl.ARRAY_BUFFER, new Float32Array(FACE_UV), gl.STATIC_DRAW);
    const idxBuf = buffer(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(FACE_TRIANGLES), gl.STATIC_DRAW);
    const mouthBuf = buffer(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(FACE_MOUTH_TRIANGLES), gl.STATIC_DRAW);
    const eyeHoleBuf = buffer(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(EYE_HOLE_TRIANGLES), gl.STATIC_DRAW);
    const capPosBuf = buffer(gl.ARRAY_BUFFER, capPos, gl.DYNAMIC_DRAW);
    const capNrmBuf = buffer(gl.ARRAY_BUFFER, capNrm, gl.DYNAMIC_DRAW);
    const capUvBuf = buffer(gl.ARRAY_BUFFER, capUv, gl.STATIC_DRAW);
    const capIdxBuf = buffer(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(capIdx), gl.STATIC_DRAW);
    const jawPosBuf = buffer(gl.ARRAY_BUFFER, jawPos, gl.DYNAMIC_DRAW);
    const segMeshBuf = buffer(gl.ARRAY_BUFFER, segMesh, gl.DYNAMIC_DRAW);
    const segCapBuf = buffer(gl.ARRAY_BUFFER, segCap, gl.DYNAMIC_DRAW);
    const segJawBuf = buffer(gl.ARRAY_BUFFER, segJaw, gl.DYNAMIC_DRAW);
    const jawNrmBuf = buffer(gl.ARRAY_BUFFER, jawNrm, gl.DYNAMIC_DRAW);
    const jawUvBuf = buffer(gl.ARRAY_BUFFER, jawUv, gl.DYNAMIC_DRAW);
    const jawIdxBuf = buffer(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(jawIdx), gl.STATIC_DRAW);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);

    const videoTex = gl.createTexture();
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, videoTex);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    const maskTex = gl.createTexture();
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D, maskTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, masks.size, masks.size, 0, gl.RGBA, gl.UNSIGNED_BYTE, masks.rgba);
    gl.generateMipmap(gl.TEXTURE_2D);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    // Highlighter (R) and contour (G) UV masks, painted once.
    const mask2Tex = gl.createTexture();
    gl.activeTexture(gl.TEXTURE2);
    gl.bindTexture(gl.TEXTURE_2D, mask2Tex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, masks.size, masks.size, 0, gl.RGBA, gl.UNSIGNED_BYTE, masks.rgba2);
    gl.generateMipmap(gl.TEXTURE_2D);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    // Previous shading mask for the cross-fade (unit 8): the same data as mask 2 until a transition starts.
    const mask2PrevTex = xfadeOn ? gl.createTexture() : null;
    function uploadPrev(data) {
      gl.activeTexture(gl.TEXTURE8);
      gl.bindTexture(gl.TEXTURE_2D, mask2PrevTex);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, masks.size, masks.size, 0, gl.RGBA, gl.UNSIGNED_BYTE, data);
      gl.generateMipmap(gl.TEXTURE_2D);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.activeTexture(gl.TEXTURE0);
    }
    if (xfadeOn) uploadPrev(masks.rgba2);
    function uploadMask2() {
      gl.activeTexture(gl.TEXTURE2);
      gl.bindTexture(gl.TEXTURE_2D, mask2Tex);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, masks.size, masks.size, 0, gl.RGBA, gl.UNSIGNED_BYTE, masks.rgba2);
      gl.generateMipmap(gl.TEXTURE_2D);
      gl.activeTexture(gl.TEXTURE0);
    }
    // Default -> personalized shading (11-06). The default is already on the screen; a measured face shape starts a background job
    // (a few ms per frame) and, when it is done, the mask changes over contourFadeMs: a GPU mix of the previous and the new mask, or
    // (fewer than 9 texture units) three stepped repaints. Nothing here waits for the analysis; a failed analysis changes nothing.
    const shade = { fitFor: null, phase: 'default', fadeAt: 0, step: 0 };
    function shadeStep(now) {
      if (shade.fitFor !== faceFitState) {
        shade.fitFor = faceFitState;
        if (faceFitState) { masks.startPersonal(faceFitState.fit); shade.phase = 'building'; }
      }
      if (shade.phase === 'building' && masks.personalReady()) {
        shade.fadeAt = now; shade.step = 0;
        if (xfadeOn) { uploadPrev(masks.snapshotPrev()); masks.setAuto('personal'); uploadMask2(); shade.phase = 'fading'; }
        else shade.phase = 'stepping';
      }
      if (shade.phase === 'stepping') {
        const want = Math.min(3, Math.ceil(3 * (now - shade.fadeAt) / Math.max(1, TUNING.contourFadeMs)));
        if (want > shade.step) {
          if (want >= 3) masks.setAuto('personal'); else masks.blendAuto(want / 3);
          uploadMask2(); shade.step = want;
        }
        if (shade.step >= 3) shade.phase = 'personalized';
      }
      if (shade.phase === 'fading' && now - shade.fadeAt >= TUNING.contourFadeMs) shade.phase = 'personalized';
    }
    function contourMix(now) {
      if (shade.phase !== 'fading') return 1;
      const t = Math.min(1, Math.max(0, (now - shade.fadeAt) / Math.max(1, TUNING.contourFadeMs)));
      return t * t * (3 - 2 * t);
    }

    // Selectable highlighter areas (mask 3), painted once.
    const mask3Tex = gl.createTexture();
    gl.activeTexture(gl.TEXTURE6);
    gl.bindTexture(gl.TEXTURE_2D, mask3Tex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, masks.size, masks.size, 0, gl.RGBA, gl.UNSIGNED_BYTE, masks.rgba3);
    gl.generateMipmap(gl.TEXTURE_2D);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    // Screen-space eye canvas (eyeliner, mascara), refreshed every frame they are on.
    const eyeTex = gl.createTexture();
    const eyeTexSize = { width: 1, height: 1 };
    gl.activeTexture(gl.TEXTURE5);
    gl.bindTexture(gl.TEXTURE_2D, eyeTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array(4));
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    // Brow canvas (green), its own texture so the eye canvas never needs an alpha channel.
    const browTex = gl.createTexture();
    const browTexSize = { width: 1, height: 1 };
    gl.activeTexture(gl.TEXTURE9);
    gl.bindTexture(gl.TEXTURE_2D, browTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array(4));
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.activeTexture(gl.TEXTURE0);

    // Blurred lip form field, refreshed with the outline.
    const formTex = gl.createTexture();
    gl.activeTexture(gl.TEXTURE4);
    gl.bindTexture(gl.TEXTURE_2D, formTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array(4));
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    // Screen-space lip outline crop, refreshed every frame from outlineCanvas.
    const outlineTex = gl.createTexture();
    gl.activeTexture(gl.TEXTURE3);
    gl.bindTexture(gl.TEXTURE_2D, outlineTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array(4));
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    const foundSkinTex = gl.createTexture();
    gl.activeTexture(gl.TEXTURE7);
    gl.bindTexture(gl.TEXTURE_2D, foundSkinTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array([0, 0, 0, 255]));
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    let lost = false;
    // The GL resources are not rebuilt in place: tell the app, which restarts this page (a fresh page is the clean recovery).
    glCanvas.addEventListener('webglcontextlost', (e) => { e.preventDefault(); lost = true; post({ type: 'crash', reason: 'webgl context lost' }); });

    function attrib(loc, buf, size) {
      if (loc < 0) return;
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, size, gl.FLOAT, false, 0, 0);
    }
    function disableAll() {
      for (const loc of [bgPos, aPos, aUv, aNormal, aLidM, aSeg]) if (loc >= 0) gl.disableVertexAttribArray(loc);
      if (aLidM >= 0) gl.vertexAttrib3f(aLidM, 1, 0, 1);
    }
    function material(zone) {
      if (zone && zone.care && MATERIALS[zone.care.kind]) return MATERIALS[zone.care.kind];
      const base = MATERIALS[zone && zone.texture] || MATERIALS.matte;
      const profile = zone && zone.applicationProfile;
      return applyProfileValues(base, profile && profile.material, MATERIAL_PROFILE_RANGES);
    }
    function shadowFinish(zone) {
      if (!zone) return SHADOW_FINISHES.matte;
      const g = zone.geometry || {};
      let base = SHADOW_FINISHES.matte;
      if (SHADOW_FINISHES[g.shadowFinish]) base = SHADOW_FINISHES[g.shadowFinish];
      else if (g.sparkle != null && g.sparkle <= 0) base = SHADOW_FINISHES.matte;
      // 11-17 v7: one glitter chip; a product whose name says metal is drawn as a metallic glitter (product AR only).
      if (base === SHADOW_FINISHES.glitter && zone.particle && zone.particle.metal && !zone.applicationProfile) base = SHADOW_FINISHES.metallic;
      else if (zone.texture === 'shimmer') base = SHADOW_FINISHES.shimmer;
      else if (zone.texture === 'glossy') base = SHADOW_FINISHES.glossy;
      const profile = zone.applicationProfile;
      return applyProfileValues(base, profile && profile.shadowFinish, SHADOW_PROFILE_RANGES);
    }

    return {
      name: version,
      shadeInfo: () => ({ phase: shade.phase, xfade: xfadeOn, mix: contourMix(performance.now()), job: masks ? masks.jobInfo() : null }),
      get lost() { return lost; },
      // Snapshot the current camera frame before detection, so image and landmarks are the same frame.
      upload() {
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, videoTex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, frameSrc || video);
      },
      uploadFoundSkin(pixels, w, h) {
        if (lost) return;
        gl.activeTexture(gl.TEXTURE7);
        gl.bindTexture(gl.TEXTURE_2D, foundSkinTex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      },
      render(W, H, commandZone, checkRestore) {
        if (glCanvas.width !== W || glCanvas.height !== H) { glCanvas.width = W; glCanvas.height = H; }
        gl.viewport(0, 0, W, H);
        gl.disable(gl.SCISSOR_TEST);
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, videoTex);

        // 1. Camera image (mirrored).
        disableAll();
        gl.disable(gl.DEPTH_TEST);
        gl.useProgram(bg.p);
        gl.uniform1i(bg.u.uVideo, 0);
        attrib(bgPos, quadBuf, 2);
        gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
        // Comparison (before | after): the left half stays the camera image, the makeup is drawn on the right half only.
        if (compare) {
          gl.enable(gl.SCISSOR_TEST);
          gl.scissor(Math.floor(W / 2), 0, W - Math.floor(W / 2), H);
        }

        // Lip layers (11-10): the colour lip, with a lip oil / balm (makeup.lipCare) over it, or the care layer alone on the bare lip.
        const lipColorZ = makeup.lip, lipCareZ = makeup.lipCare;
        const lip = lipColorZ || lipCareZ || null;
        const careOver = lipColorZ && lipCareZ ? lipCareZ : null;
        const careAny = careOver || (lip && lip.care ? lip : null);
        const blush = makeup.blush, eye = makeup.eyeshadow;
        const liner = makeup.eyeliner || null;
        const browZ = makeup.brow || null;
        const foundZ = makeup.foundation || null;
        // Mascara paints on celebrity/style looks. Explore chips never set it.
        const mascara = makeup.mascara || null;
        const hl = makeup.highlighter || null;
        const contourZ = makeup.contour || null;
        // The shading jobs (default warm-up, personalized mask) run a few ms per frame, with or without a face.
        if (masks && masks.stepJob) masks.stepJob(TUNING.jobBudgetMs);
        if (!hasFace) return false;
        if (TUNING.faceFit && (hl || contourZ)) {
          guard('measure', () => faceFitStep(performance.now(), W, H));
          const hlStyle = hl && hl.geometry && hl.geometry.hlStyle || '';
          const coStyle = contourZ ? 'auto' : '';
          const hlLay = hl && !hlStyle && TUNING.hlFaceLayout ? hlLayout(hl.geometry, faceFitState) : null;
          const key = hlStyle + '|' + coStyle + '|' + (faceFitState ? faceFitState.rec.join() : 'none') + '|' + (hlLay ? hlLay.shape + ':' + hlLay.areas.join(',') : '');
          if (key !== faceFitKey && masks && masks.repaintHlContour) {
            faceFitKey = key;
            hlLayoutHud = hlLay ? hlLay.shape + ' ' + hlLay.areas.join(',') : (hlStyle || 'off');
            guard('repaint', () => {
              masks.repaintHlContour(hlStyle, coStyle, faceFitState ? faceFitState.fit : null, hlLay);
              gl.activeTexture(gl.TEXTURE2);
              gl.bindTexture(gl.TEXTURE_2D, mask2Tex);
              gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, masks.size, masks.size, 0, gl.RGBA, gl.UNSIGNED_BYTE, masks.rgba2);
              gl.generateMipmap(gl.TEXTURE_2D);
              gl.activeTexture(gl.TEXTURE0);
            });
          }
          if (TUNING.shadePersonalize && contourZ && masks) guard('shade', () => shadeStep(performance.now()));
        }
        if (!(lip || blush || eye || liner || browZ || foundZ || mascara || hl || contourZ)) {
          if ((commandZone || checkRestore) && gl.getError() !== gl.NO_ERROR) throw new Error('AR render failed');
          return !!checkRestore;
        }

        gl.bindBuffer(gl.ARRAY_BUFFER, posBuf);
        gl.bufferSubData(gl.ARRAY_BUFFER, 0, meshPos);
        gl.bindBuffer(gl.ARRAY_BUFFER, nrmBuf);
        gl.bufferSubData(gl.ARRAY_BUFFER, 0, meshNrm);

        // 2. Face mesh with makeup; depth test keeps the near side when the head turns.
        gl.enable(gl.DEPTH_TEST);
        gl.depthFunc(gl.LESS);
        gl.clear(gl.DEPTH_BUFFER_BIT);
        disableAll();
        gl.useProgram(mesh.p);
        attrib(aPos, posBuf, 3);
        attrib(aUv, uvBuf, 2);
        attrib(aNormal, nrmBuf, 3);
        if (segWarpDirty) {
          gl.bindBuffer(gl.ARRAY_BUFFER, segMeshBuf); gl.bufferSubData(gl.ARRAY_BUFFER, 0, segMesh);
          gl.bindBuffer(gl.ARRAY_BUFFER, segCapBuf); gl.bufferSubData(gl.ARRAY_BUFFER, 0, segCap);
          gl.bindBuffer(gl.ARRAY_BUFFER, segJawBuf); gl.bufferSubData(gl.ARRAY_BUFFER, 0, segJaw);
          segWarpDirty = false;
        }
        attrib(aSeg, segMeshBuf, 2);
        gl.activeTexture(gl.TEXTURE1);
        gl.bindTexture(gl.TEXTURE_2D, maskTex);
        const u = mesh.u;
        gl.activeTexture(gl.TEXTURE2);
        gl.bindTexture(gl.TEXTURE_2D, mask2Tex);
        gl.uniform1i(u.uMask2, 2);
        if (mask2PrevTex) {
          gl.activeTexture(gl.TEXTURE8);
          gl.bindTexture(gl.TEXTURE_2D, mask2PrevTex);
          gl.uniform1i(u.uMask2Prev, 8);
          gl.activeTexture(gl.TEXTURE0);
          gl.uniform1f(u.uContourMix, contourMix(performance.now()));
        }
        const innerPt = eye && eye.geometry && eye.geometry.innerPoint ? eye.geometry.innerPoint : null;
        const eyesOn = liner || mascara || innerPt || browZ ? drawEyes(W, H, liner, mascara, eye, browZ) : false;
        eyeDbg.liner = liner ? liner.hex : '-'; eyeDbg.mascara = mascara ? mascara.hex : '-';
        eyeDbg.lashes = mascara && mascara.geometry && Array.isArray(mascara.geometry.falseLash) ? mascara.geometry.falseLash.length : 0;
        eyeDbg.on = !!eyesOn; eyeDbg.cw = eyeCanvas.width; eyeDbg.ch = eyeCanvas.height;
        gl.activeTexture(gl.TEXTURE5);
        gl.bindTexture(gl.TEXTURE_2D, eyeTex);
        if (eyesOn) uploadEyeLayer(gl, eyeCanvas, eyeTexSize);
        gl.uniform1i(u.uEye, 5);
        gl.activeTexture(gl.TEXTURE9);
        gl.bindTexture(gl.TEXTURE_2D, browTex);
        if (eyesOn && (browZ || mascara)) uploadEyeLayer(gl, browCanvas, browTexSize);
        gl.uniform1i(u.uBrowTex, 9);
        gl.activeTexture(gl.TEXTURE5);   // leave the active unit as before this texture existed
        if (eyesOn) gl.uniform4f(u.uEyeRect, eyeRect[0], eyeRect[1], eyeRect[2], eyeRect[3]);
        else gl.uniform4f(u.uEyeRect, -2, -2, 1, 1);
        gl.uniform1f(u.uEyeHole, 0);
        gl.uniform1f(u.uCap, 0);
        gl.uniform1f(u.uContourDebug, TUNING.contourDebug ? 1 : 0);
        gl.uniform1f(u.uJawCap, 0);
        // With the skin mask the hairline is cut per pixel, so the cap's own top fade moves up out of the visible forehead.
        gl.uniform1f(u.uCapFade, foundZ && foundSkinReady ? TUNING.foundCapFadeMasked : TUNING.foundCapFade);
        gl.uniform1f(u.uEyeSoft, Math.max(0.6, 0.9 * light.blur));
        const hlMat = material(hl), blushMat = material(blush);
        const hlAlb = hl ? hexToLinear(hl.hex) : [0, 0, 0], contourAlb = contourZ ? hexToLinear(contourZ.hex) : [0, 0, 0];
        const linerAlb = liner ? hexToLinear(liner.hex) : [0, 0, 0], mascaraAlb = mascara ? hexToLinear(mascara.hex) : [0, 0, 0];
        // 11-17: a product shadow (not a video look) is layered: without a second colour the same hex is packed again
        // at the outer V / crease; the second colour (point shade) goes there instead.
        const eyeZoned = !!(eye && !eye.applicationProfile);
        const eyeSelf = eyeZoned && !eye.hexTo;
        const eyeAlb2 = eye && eye.hexTo ? hexToLinear(eye.hexTo) : eyeSelf ? hexToLinear(eye.hex) : [0, 0, 0];
        gl.uniform3f(u.uShadow2Albedo, eyeAlb2[0], eyeAlb2[1], eyeAlb2[2]);
        gl.uniform1f(u.uShadow2Cov, eye && eye.hexTo ? clamp01(eye.intensity) * TUNING.shadow2Coverage : 0);
        if (eyeSelf) gl.uniform1f(u.uShadow2Cov, clamp01(eye.intensity) * TUNING.shadowDepthSelf * Math.sqrt(Math.min(1, shadowOpacity(eye, shadowFinish(eye)) / 0.7)));
        gl.uniform1f(u.uShadowZoned, eyeZoned ? 1 : 0);
        gl.uniform1f(u.uShadowLift, TUNING.shadowLift);
        gl.uniform1f(u.uShadowInnerSheer, TUNING.shadowInnerSheer);
        gl.uniform1f(u.uShadowMetal, eye && shadowFinish(eye).metal ? 1 : 0);
        gl.uniform4f(u.uShadowEye0, FACE_UV[266], FACE_UV[267], FACE_UV[66], FACE_UV[67]);       // 133 inner, 33 outer
        gl.uniform4f(u.uShadowEye1, FACE_UV[724], FACE_UV[725], FACE_UV[526], FACE_UV[527]);     // 362 inner, 263 outer
        // Which side of each corner line the lid is on: the side of the upper-lid midpoint (159 / 386).
        const lidSide = (inner, outer, mid) => {
          const dx = FACE_UV[2 * outer] - FACE_UV[2 * inner], dy = FACE_UV[2 * outer + 1] - FACE_UV[2 * inner + 1];
          return dx * (FACE_UV[2 * mid + 1] - FACE_UV[2 * inner + 1]) - dy * (FACE_UV[2 * mid] - FACE_UV[2 * inner]) >= 0 ? 1 : -1;
        };
        gl.uniform2f(u.uShadowUp, lidSide(133, 33, 159), lidSide(362, 263, 386));
        // 11-17 v4: each eye's corner axis on screen (view x right, y up; the video is mirrored and y-down) so a grain's
        // facet tilt turns with the face instead of staying fixed to the screen.
        const lidAxis = (a, b) => { const x = -(sx[a] - sx[b]) * W, y = -(sy[a] - sy[b]) * H, m = Math.hypot(x, y) || 1; return [x / m, y / m]; };
        const ax0 = lidAxis(33, 133), ax1 = lidAxis(263, 362);
        gl.uniform4f(u.uLidAxis, ax0[0], ax0[1], ax1[0], ax1[1]);
        const innerAlb = innerPt ? hexToLinear(innerPt.hex) : [0, 0, 0];
        gl.uniform3f(u.uInnerAlbedo, innerAlb[0], innerAlb[1], innerAlb[2]);
        gl.uniform1f(u.uInnerCov, innerPt ? clamp01(innerPt.a1) : 0);
        gl.activeTexture(gl.TEXTURE6);
        gl.bindTexture(gl.TEXTURE_2D, mask3Tex);
        gl.uniform1i(u.uMask3, 6);
        const hlAreas = hl && hl.geometry && hl.geometry.areas;
        const hasArea = (name) => (hlAreas && hlAreas.indexOf(name) >= 0 ? 1 : 0);
        gl.uniform1f(u.uHlLegacy, TUNING.hlFaceLayout || !hlAreas ? 1 : 0);
        gl.uniform4f(u.uHlAreas, hasArea('forehead'), hasArea('nose_bridge'), hasArea('under_eye'), hasArea('chin'));
        gl.uniform3f(u.uHlAlbedo, hlAlb[0], hlAlb[1], hlAlb[2]);
        const hlGain = hl && hl.geometry && hl.geometry.intensity != null ? clamp01(hl.geometry.intensity) : 1;
        const hlI = hl ? clamp01(hl.intensity) : 0;
        const hlS = !TUNING.hlNatural ? hlI : hlI <= 0 ? 0 : (TUNING.hlSlider[0] + (TUNING.hlSlider[1] - TUNING.hlSlider[0]) * hlI) * Math.min(1, hlI / 0.05);
        let hlCov = hl ? hlS * TUNING.hlCoverage * hlGain : 0;
        if (hl && hl.applicationProfile) hlCov = profileCoverage(hl, hlCov);
        gl.uniform1f(u.uHlCov, hlCov);
        gl.uniform1f(u.uHlFlake, hl ? hlMat.flake * TUNING.shimmerFlake * hlS * pearlExposure(shownLight.skinMeanLum) : 0);
        gl.uniform1f(u.uHlNat, TUNING.hlNatural ? 1 : 0);
        gl.uniform3f(u.uHlLift, TUNING.hlLift, TUNING.hlTint, 0);
        gl.uniform3f(u.uHlGloss, TUNING.hlGloss, TUNING.hlGlint, 0);
        gl.uniform2f(u.uHlHead, TUNING.hlHeadroom[0], TUNING.hlHeadroom[1]);
        gl.uniform2f(u.uHlRel, TUNING.hlRelief[0], TUNING.hlRelief[1]);
        gl.uniform2f(u.uHlSkin, TUNING.hlForeheadSkin[0], TUNING.hlForeheadSkin[1]);
        gl.uniform1f(u.uHlSkinOn, hl && foundSkinReady ? 1 : 0);
        gl.uniform1f(u.uHlGlintScale, TUNING.hlGlintScale);
        gl.uniform1f(u.uHlGlintDensity, TUNING.hlGlintDensity);
        gl.uniform1f(u.uHlGlow, profileGain(hl, 'glow', 4));
        gl.uniform3f(u.uContourAlbedo, contourAlb[0], contourAlb[1], contourAlb[2]);
        gl.uniform2f(u.uVolume, TUNING.hlContourVolume ? TUNING.volumeGain[0] : 0, TUNING.hlContourVolume ? TUNING.volumeGain[1] : 0);
        gl.uniform1f(u.uVolLight, TUNING.volumeLight);
        const jawShade = !!contourZ;
        gl.uniform1f(u.uContourCov, contourZ ? clamp01(contourZ.intensity) * (jawShade ? 0.85 : TUNING.contourCoverage) : 0);
        if (contourZ && contourZ.applicationProfile) gl.uniform1f(u.uContourCov, profileCoverage(contourZ, clamp01(contourZ.intensity) * (jawShade ? 0.85 : TUNING.contourCoverage)));
        const eyeFinish = shadowFinish(eye);
        gl.uniform3f(u.uFaceRough, blushMat.roughness, eyeFinish.roughness, hlMat.roughness);
        gl.uniform1f(u.uFaceSheen, TUNING.faceSheen);
        gl.uniform1f(u.uPowderTint, jawShade ? 0.32 : TUNING.powderTint);
        gl.uniform3f(u.uLinerAlbedo, linerAlb[0], linerAlb[1], linerAlb[2]);
        const linerGeo = liner ? Object.assign({}, TUNING.liner, liner.geometry || {}) : null;
        gl.uniform1f(u.uLinerCov, liner ? EYELINER_DARK.opacity : 0);
        if (liner && liner.applicationProfile) gl.uniform1f(u.uLinerCov, profileCoverage(liner, EYELINER_DARK.opacity));
        gl.uniform1f(u.uLinerAA, 0.5 + 0.25 * (TUNING.linerEdgeSoft[0] + TUNING.linerEdgeSoft[1]));
        gl.uniform1f(u.uLinerSoft, liner ? clamp01(linerGeo.linerSoftness || 0) : 0);
        gl.uniform1f(u.uLashBand, mascara ? TUNING.lashRootBand : 0);
        gl.uniform1f(u.uLashGloss, mascara ? (mascara.applicationProfile && typeof mascara.applicationProfile.lashGloss === 'number' ? clamp(mascara.applicationProfile.lashGloss, 0, 0.5) : TUNING.lashGloss) : 0);
        gl.uniform1f(u.uBrowHairDepth, EYEBROW_PRESET.hairDepth);
        gl.uniform1f(u.uBrowShift, EYEBROW_PRESET.hairShift);
        gl.uniform1f(u.uLashCore, mascara ? TUNING.lashCore : 0);
        gl.uniform1f(u.uLinerShade, liner ? TUNING.linerShade : 0);
        gl.uniform3f(u.uMascaraAlbedo, mascaraAlb[0], mascaraAlb[1], mascaraAlb[2]);
        gl.uniform1f(u.uMascaraCov, mascara ? 0.55 + 0.35 * clamp01(mascara.intensity) : 0);
        if (mascara && mascara.applicationProfile) gl.uniform1f(u.uMascaraCov, profileCoverage(mascara, 0.55 + 0.35 * clamp01(mascara.intensity)));
        const foundAlb = foundZ ? hexToLinear(foundZ.hex) : [0, 0, 0];
        gl.uniform3f(u.uFoundAlbedo, foundAlb[0], foundAlb[1], foundAlb[2]);
        const foundC = foundZ ? clamp01(foundZ.intensity) : 0;
        const span = (r) => r[0] + (r[1] - r[0]) * foundC;
        gl.uniform1f(u.uFoundCov, foundZ ? span(TUNING.foundCoverage) : 0);
        if (foundZ && foundZ.applicationProfile) gl.uniform1f(u.uFoundCov, profileCoverage(foundZ, span(TUNING.foundCoverage)));
        const shown = glideLight(performance.now());
        const lookSkin = profileSkin(foundZ);
        // Quality-first: the look skin stays full unless fps is near-unusable (fps===0 = first second, full).
        const lookSkinGate = fps === 0 || fps >= TUNING.lookSkinMinFps ? 1 : fps >= TUNING.lookSkinHardFps ? TUNING.lookSkinSoft : 0;
        const lookWideGate = fps === 0 || fps >= TUNING.lookSkinMinFps ? 1 : 0;
        const skinTint = lookSkin
          ? profileLightAdapt(foundZ, lookSkin.tint, shown.color, shown.exposure, light.colorConf)
          : [0.5, 0.5, 0.5];
        gl.uniform3f(u.uSkinTint, skinTint[0], skinTint[1], skinTint[2]);
        gl.uniform1f(u.uSkinTone, lookSkin ? lookSkin.tone * lookSkinGate : 0);
        gl.uniform1f(u.uSkinClean, lookSkin ? lookSkin.clean * lookSkinGate : 0);
        gl.uniform1f(u.uSkinWide, profileGain(foundZ, 'skinWide', 1) * lookWideGate);
        gl.uniform1f(u.uSkinEven, profileGain(foundZ, 'skinEven', 1) * lookSkinGate);
        gl.uniform1f(u.uLookToneMap, profileGain(foundZ, 'toneMap', 1));
        gl.uniform1f(u.uFoundOpaque, span(TUNING.foundOpaque));
        gl.uniform1f(u.uFoundShadeMax, TUNING.foundShadeMax);
        gl.uniform2f(u.uFoundHair, TUNING.foundHair[0], TUNING.foundHair[1]);
        gl.uniform2f(u.uFoundTone, TUNING.foundTone[0], TUNING.foundTone[1]);
        gl.activeTexture(gl.TEXTURE7);
        gl.bindTexture(gl.TEXTURE_2D, foundSkinTex);
        gl.uniform1i(u.uFoundSkin, 7);
        const jawShadeOn = !!contourZ;
        const jawSpan = Math.max(1e-4, Math.abs(sx[234] - sx[454]));
        const jawYaw = (sz[234] - sz[454]) / jawSpan;
        gl.uniform1f(u.uJawCullOn, jawShadeOn ? 1 : 0);
        gl.uniform1f(u.uJawYaw, jawYaw);
        gl.uniform1f(u.uFoundSkinOn, (foundZ || jawShadeOn || browZ) && foundSkinReady ? 1 : 0);
        gl.uniform1f(u.uSegWarp, TUNING.foundSegWarp && segWarpReady && foundSkinReady ? 1 : 0);
        const jawFloor = jawShadeOn && foundSkinReady ? TUNING.jawLowerFloor : 0;
        gl.uniform2f(u.uJawFloor, jawFloor * jawOcc[0], jawFloor * jawOcc[1]);
        gl.uniform1f(u.uFoundFloor, foundZ && foundSkinReady ? TUNING.foundLowerFloor * foundOcc : 0);
        gl.uniform2f(u.uFoundLowerV, TUNING.foundLowerV[0], TUNING.foundLowerV[1]);
        const occOn = TUNING.makeupOcclusion && foundSkinReady && occMakeupOn();
        gl.uniform1f(u.uOccOn, occOn ? 1 : 0);
        gl.uniform3f(u.uOccGate, occOn ? occGate.lip : 1, occOn ? occGate.eye : 1, occOn ? occGate.cheek : 1);
        const browAlb = browZ ? hexToLinear(browZ.hex) : [0, 0, 0];
        gl.uniform3f(u.uBrowAlbedo, browAlb[0], browAlb[1], browAlb[2]);
        gl.uniform1f(u.uBrowCov, browZ ? clamp01(browZ.intensity) * EYEBROW_PRESET.baseOpacity : 0);
        if (browZ && browZ.applicationProfile) gl.uniform1f(u.uBrowCov, profileCoverage(browZ, clamp01(browZ.intensity) * EYEBROW_PRESET.baseOpacity));
        gl.uniform1f(u.uBrowPowder, EYEBROW_PRESET.powder);
        gl.uniform1f(u.uBrowLift, EYEBROW_PRESET.lift);
        gl.uniform2f(u.uBrowBang, EYEBROW_PRESET.bangSkin[0], EYEBROW_PRESET.bangSkin[1]);
        if (browZ) {
          const bg = browGuides(W, H);
          gl.uniform2fv(u.uBrowSkin, bg.skin);
          gl.uniform2fv(u.uBrowHead, bg.head);
          gl.uniform2fv(u.uBrowTail, bg.tail);
          gl.uniform2fv(u.uBrowUp, bg.up);
          gl.uniform1f(u.uBrowSoft, Math.max(1, EYEBROW_PRESET.softness * bg.height));
          gl.uniform1f(u.uBrowHpx, Math.max(2, bg.height));
        } else { gl.uniform1f(u.uBrowSoft, 1); gl.uniform1f(u.uBrowHpx, 2); }
        gl.uniform1f(u.uBrowSkinFloor, EYEBROW_PRESET.skinFloor);
        gl.uniform1f(u.uBrowHairEdge, EYEBROW_PRESET.hairEdge);
        gl.uniform1f(u.uBrowHeadSoft, EYEBROW_PRESET.headSoft);
        gl.uniform1f(u.uBrowTailFade, EYEBROW_PRESET.tailFade);
        gl.uniform1f(u.uBrowZoneSoft, EYEBROW_PRESET.zoneSoft);
        gl.uniform1f(u.uBrowFringeOn, browZ && foundSkinReady ? EYEBROW_PRESET.fringeGuard : 0);
        const outlineOn = lip ? drawLipOutline(W, H, lip.geometry) : false;
        gl.activeTexture(gl.TEXTURE3);
        gl.bindTexture(gl.TEXTURE_2D, outlineTex);
        if (outlineOn) gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, outlineCanvas);
        gl.uniform1i(u.uOutline, 3);
        // No outline (no lip shade) → rect off screen, so outlineAt is 0 everywhere.
        if (outlineOn) gl.uniform4f(u.uOutlineRect, outlineRect[0], outlineRect[1], outlineRect[2], outlineRect[3]);
        else gl.uniform4f(u.uOutlineRect, -2, -2, 1, 1);
        // Outline edge as soft as the camera's own blur; volume reach a share of this lip's thickness.
        const lipThickNow = 0.5 * (lipThick.up + lipThick.low);
        lipThickSm = lipThickSm > 0 ? lipThickSm + TUNING.lipThickSmooth * (lipThickNow - lipThickSm) : lipThickNow;
        const lipThickPx = lipThickSm;
        gl.uniform1f(u.uOutlineSoft, clamp(Math.max(TUNING.lipEdgeBlurK * light.blur, TUNING.lipEdgeFeatherK * lipThickPx), 0.5, Math.max(TUNING.lipEdgeSoftMax, TUNING.lipEdgeSoftMaxK * lipThickPx)));
        gl.uniform3f(u.uLipFeather, TUNING.lipEdgeInset[0], TUNING.lipEdgeInset[1], TUNING.lipEdgeInset[2]);
        gl.activeTexture(gl.TEXTURE4);
        gl.bindTexture(gl.TEXTURE_2D, formTex);
        if (outlineOn && TUNING.lipForm) gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, formCanvas);
        gl.uniform1i(u.uForm, 4);
        gl.uniform2f(u.uFormStep, formStep[0], formStep[1]);
        gl.uniform1f(u.uFormTilt, TUNING.formTilt);
        gl.uniform1f(u.uLowPx, Math.max(3, TUNING.lowReach * 0.5 * (lipThick.up + lipThick.low)));
        gl.uniform1f(u.uLipVolume, TUNING.lipVolume);
        gl.uniform1f(u.uFormOn, TUNING.lipForm ? 1 : 0);
        gl.uniform2f(u.uGlossMax, TUNING.glossMax[0], TUNING.glossMax[1]);
        if (TUNING.lightModel === 'sh9') {
          const sizeK = 1 + TUNING.lightShSizeSpread * (1 - 2 * clamp(light.shDirectional, 0, 1));
          gl.uniform2f(u.uLightSize, TUNING.lightSize[0] * sizeK, TUNING.lightSize[1] * sizeK);
        } else {
          gl.uniform2f(u.uLightSize, TUNING.lightSize[0], TUNING.lightSize[1]);
        }
        gl.uniform1f(u.uWideGloss, careAny ? TUNING.wideGloss * (careAny.care.kind === 'oil' ? TUNING.careWideOil : TUNING.careWideBalm) : TUNING.wideGloss);
        gl.uniform3f(u.uMouthN, mouthN[0], mouthN[1], mouthN[2]);
        gl.uniform1f(u.uGlossGain, TUNING.glossGain);
        gl.uniform1f(u.uFrontGloss, TUNING.frontGloss);
        gl.uniform1f(u.uGlossFlat, TUNING.glossFlat);
        gl.uniform4f(u.uEnvGloss, TUNING.glossEnv, TUNING.glossEnvSoft, TUNING.lipLineCount, TUNING.lipLineCut);
        gl.uniform4f(u.uGlossShape, TUNING.glossShape[0], TUNING.glossShape[1], TUNING.glossShape[2], TUNING.glossShape[3]);
        gl.uniform3f(u.uGlossTone, TUNING.glossTone[0], TUNING.glossTone[1], TUNING.glossTone[2]);
        gl.uniform1f(u.uHlLocal, TUNING.hlLocal);
        gl.uniform1f(u.uHlBlown, TUNING.hlBlown);
        gl.uniform1f(u.uLipFill, TUNING.lipFill);
        gl.uniform1f(u.uTeethGuard, TUNING.lipTeethGuard && outlineOn && !mouthClosed() ? 1 : 0);
        gl.uniform2f(u.uTeethSat, TUNING.teethSat[0], TUNING.teethSat[1]);
        gl.uniform1f(u.uTeethDark, TUNING.teethDark);
        gl.uniform2f(u.uHlSat, TUNING.hlSat[0], TUNING.hlSat[1]);
        gl.uniform1f(u.uOpaqueShadeGamma, TUNING.opaqueShadeGamma);
        const lipMat = material(lip), eyeMat = material(eye);
        const lipBare = [0, 1, 2].map((c) => light.lipColor[c] / Math.max(1e-3, shown.color[c] * Math.max(1e-3, shown.exposure)));
        const lipAlb = onLipAlbedo(lip, lipMat, profileLightAdapt(
          lip,
          profilePigment(lip, lip ? hexToLinear(lip.hex) : [0, 0, 0], light.skinColor),
          shown.color, shown.exposure, light.colorConf,
        ), lipBare);
        const blushAlb = profileLightAdapt(
          blush,
          profilePigment(blush, blush ? hexToLinear(blush.hex) : [0, 0, 0], light.skinColor),
          shown.color, shown.exposure, light.colorConf,
        );
        const eyeAlb = eye ? hexToLinear(eye.hex) : [0, 0, 0];
        const exposure = shown.exposure;
        gl.uniform1i(u.uVideo, 0);
        gl.uniform1i(u.uMask, 1);
        gl.uniform2f(u.uViewport, W, H);
        gl.uniform3f(u.uLightColor, shown.color[0], shown.color[1], shown.color[2]);
        if (TUNING.lightDirGlide) {
          gl.uniform3f(u.uLightDir, shown.dir[0], shown.dir[1], shown.dir[2]);
          gl.uniform1f(u.uLightStrength, shown.strength);
          gl.uniform1f(u.uLightConf, shown.conf);
        } else {
          gl.uniform3f(u.uLightDir, light.dir[0], light.dir[1], light.dir[2]);
          gl.uniform1f(u.uLightStrength, light.strength);
          gl.uniform1f(u.uLightConf, light.dirConf);
        }
        gl.uniform1f(u.uLightModel, TUNING.lightModel === 'sh9' && TUNING.lightShVolume ? 1 : 0);
        gl.uniform1fv(u.uLightSH, TUNING.lightDirGlide ? shown.sh : light.sh);
        gl.uniform1f(u.uExposure, exposure);
        gl.uniform1f(u.uLipMeanLum, light.lipMeanLum);
        gl.uniform1f(u.uSkinMeanLum, shown.skinMeanLum);
        gl.uniform3f(u.uLipAlbedo, lipAlb[0], lipAlb[1], lipAlb[2]);
        gl.uniform1f(u.uLipCov, lip ? lipCoverage(lip, lipMat) : 0);
        if (lip && lip.applicationProfile) gl.uniform1f(u.uLipCov, clamp01(profileCoverage(lip, lipCoverage(lip, lipMat))
          * lookLipDarkLift(lip, Array.from(light.lipColor), Array.from(light.skinColor))));
        const careMat = careAny ? material(careAny) : null;
        gl.uniform1f(u.uLipGlossCov, lip ? (careOver ? Math.max(lipCoverage(lip, lipMat), lipGlossCoverage(careOver, careMat)) : lipGlossCoverage(lip, lipMat)) : 0);
        gl.uniform1f(u.uGlossRough, careOver ? Math.min(lipMat.roughness, careMat.roughness) : lipMat.roughness);
        gl.uniform1f(u.uGlossKnee, careAny ? TUNING.careKnee : 0);
        gl.uniform1f(u.uSharpW, careAny ? (careAny.care.kind === 'oil' ? TUNING.careSharpOil : TUNING.careSharpBalm) : 1);
        gl.uniform1f(u.uLipSheenK, lip && lip.care ? clamp01(lip.care.tint) * 0.5 : 1);
        gl.uniform1f(u.uLipRough, lipMat.roughness);
        gl.uniform1f(u.uLipSpec, careOver ? Math.max(lipMat.specular, careMat.specular) : lipMat.specular);
        gl.uniform1f(u.uLipFlake, lip ? lipMat.flake * TUNING.shimmerFlake * clamp01(lip.intensity) * pearlExposure(shownLight.skinMeanLum) : 0);
        gl.uniform1f(u.uLipOn, lipEffectEnabled(lip) ? 1 : 0);
        gl.uniform3f(u.uBlushAlbedo, blushAlb[0], blushAlb[1], blushAlb[2]);
        gl.uniform1f(u.uBlushCov, blush ? clamp01(blush.intensity) * TUNING.blushCoverage : 0);
        if (blush && blush.applicationProfile) gl.uniform1f(u.uBlushCov, profileCoverage(blush, clamp01(blush.intensity) * TUNING.blushCoverage));
        gl.uniform1f(u.uBlushSoft, profileGain(blush, 'softLight', 8));
        gl.uniform1f(u.uBlushColor, profileGain(blush, 'blushColor', 8));
        const blushGeo = blush && blush.geometry;
        const blushDyn = !!(blushGeo && (blushGeo.blushPlacement || blushGeo.blushSize != null || blushGeo.blushSoftness != null));
        gl.uniform1f(u.uBlushDyn, blushDyn ? 1 : 0);
        if (blushDyn) {
          const sh = blushShape(blushGeo.blushPlacement || 'apple', clamp(blushGeo.blushSize == null ? 1 : blushGeo.blushSize, 0.4, 2.5));
          gl.uniform4f(u.uBlushE0, sh[0].e[0], sh[0].e[1], sh[0].e[2], sh[0].e[3]);
          gl.uniform3f(u.uBlushR0, sh[0].r[0], sh[0].r[1], sh[0].r[2]);
          gl.uniform4f(u.uBlushE1, sh[1].e[0], sh[1].e[1], sh[1].e[2], sh[1].e[3]);
          gl.uniform3f(u.uBlushR1, sh[1].r[0], sh[1].r[1], sh[1].r[2]);
          gl.uniform1f(u.uBlushInner, 1 - 0.9 * clamp01(blushGeo.blushSoftness == null ? 0.6 : blushGeo.blushSoftness));
        }
        const noseFlush = blushDyn ? profileGain(blush, 'noseFlush', 1) : 0;
        gl.uniform1f(u.uBlushNoseA, noseFlush);
        if (noseFlush > 0) {
          const nose = noseFlushShape();
          gl.uniform4f(u.uBlushNose, nose[0], nose[1], nose[2], nose[3]);
        }
        gl.uniform3f(u.uShadowAlbedo, eyeAlb[0], eyeAlb[1], eyeAlb[2]);
        gl.uniform1f(u.uShadowCov, eye ? clamp01(eye.intensity) * shadowOpacity(eye, eyeFinish) : 0);
        if (eye && eye.applicationProfile) gl.uniform1f(u.uShadowCov, profileCoverage(eye, clamp01(eye.intensity) * eyeFinish.opacity));
        const eg = eye && eye.geometry;
        gl.uniform1f(u.uShadowFlake, eye && eyeFinish.sparkleDensity > 0 ? clamp01(eye.intensity) : 0);
        const isGlitter = eyeFinish.sparkleDensity >= 0.7;
        const sparkle2 = TUNING.lidSparkle && eye && eyeFinish.sparkleDensity > 0;
        if (sparkle2) {
          const scale = isGlitter ? TUNING.lidGlitterScale : TUNING.lidShimmerScale;
          const lid = lidSparkleState(W, H);
          gl.bindBuffer(gl.ARRAY_BUFFER, lidMBuf);
          gl.bufferSubData(gl.ARRAY_BUFFER, 0, fillLidMetric(W, H, scale));
          attrib(aLidM, lidMBuf, 3);
          gl.uniform1f(u.uShadowFlakeScale, scale);
          gl.uniform1f(u.uShadowFlakeDensity, isGlitter ? TUNING.lidGlitterDensity : eyeFinish.sparkleDensity);
          gl.uniform1f(u.uLidOpen, lid.open);
          gl.uniform1f(u.uLidGlitter, isGlitter ? 1 : 0);
          gl.uniform1f(u.uLidGrainRad, TUNING.lidGrainRad[isGlitter ? 1 : 0]);
          gl.uniform1f(u.uLidMinGrainPx, TUNING.lidMinGrainPx);
          gl.uniform1f(u.uLidGlitterPower, TUNING.lidGlitterPower);
          gl.uniform1f(u.uLidGlitterGain, TUNING.lidGlitterGain);
          gl.uniform1f(u.uLidGlitterBase, TUNING.lidGlitterBase);
          gl.uniform1f(u.uLidShimmerBase, TUNING.lidShimmerBase);
          gl.uniform1f(u.uLidSheen, TUNING.lidSheen);
        } else {
          gl.uniform1f(u.uShadowFlakeScale, isGlitter ? TUNING.glitterScale : TUNING.shimmerScale);
          gl.uniform1f(u.uShadowFlakeDensity, eyeFinish.sparkleDensity);
        }
        gl.uniform1f(u.uLidSparkle, sparkle2 ? 1 : 0);
        gl.uniform1f(u.uShadowSpec, eyeFinish.specular);
        // 11-17 v2 product lid pearl / sheen per finish (the shader reads them only for product shadows).
        const eyeFinishId = Object.keys(SHADOW_FINISHES).find((k) => SHADOW_FINISHES[k] === eyeFinish) || 'matte';
        const pu = pearlUniforms(eyeFinishId);
        gl.uniform4f(u.uPearlA, pu.a[0], pu.a[1], pu.a[2], pu.a[3]);
        gl.uniform4f(u.uPearlB, pu.b[0], pu.b[1], pu.b[2], pu.b[3]);
        gl.uniform4f(u.uPearlC, pu.c[0], pu.c[1], pu.c[2], pu.c[3]);
        gl.uniform4f(u.uPearlD, pu.d[0], pu.d[1], pu.d[2], pu.d[3]);
        // 11-17 v7 Voronoi pearl of this finish at the fixed capture values (none for matte / satin / glossy: density 0).
        const vu = eye && !eye.applicationProfile ? voroUniforms(eyeFinishId, eye.particle) : null;
        gl.uniform4f(u.uVoroA, vu ? vu.a[0] : 1, vu ? vu.a[1] : 0, vu ? vu.a[2] : 0.5, vu ? vu.a[3] : 0);
        gl.uniform4f(u.uVoroB, vu ? vu.b[0] : 0, vu ? vu.b[1] : 0, vu ? vu.b[2] : 1, vu ? vu.b[3] : 0);
        gl.uniform4f(u.uVoroC, vu ? vu.c[0] : 0, vu ? vu.c[1] : 0, vu ? vu.c[2] : 0, vu ? vu.c[3] : 0.3);
        gl.uniform1f(u.uVoroEdge, vu ? vu.edge : 0.5);
        gl.uniform4f(u.uVoroD, vu ? vu.d[0] : 0, vu ? vu.d[1] : 0, vu ? vu.d[2] : 0, vu ? vu.d[3] : 0);
        gl.uniform1f(u.uPearl, eg && eg.pearl ? clamp(eg.pearl, 0, 0.5) : 0);
        gl.uniform1f(u.uSpecMax, TUNING.specMax);
        gl.uniform1f(u.uFlakeDensity, TUNING.flakeDensity);
        gl.uniform1f(u.uFlakeScale, (eyeMat.flake || hlMat.flake || lipMat.flake) ? TUNING.flakeScaleShimmer : TUNING.flakeScale);
        gl.uniform2f(u.uTexel, 1 / W, 1 / H);
        gl.uniform1f(u.uLipRed, light.lipRed);
        gl.uniform1f(u.uSkinRed, light.skinRed);
        gl.uniform1f(u.uRefine, clamp((light.lipRed - light.skinRed - TUNING.refineMinContrast) / TUNING.refineMinContrast, 0, 1));
        gl.uniform1f(u.uLipDetailGain, lipMat.detail * (careOver ? careMat.detail : 1) * TUNING.creaseGain);
        gl.uniform1f(u.uLipTranslucent, lipMat.translucent);
        gl.uniform3f(u.uMatteSpec, TUNING.matteSpecMask[0], TUNING.matteSpecMask[1], TUNING.matteSpecMask[2]);
        gl.uniform2f(u.uDepthMatch, lipMat.shadeMatch || 0, TUNING.lipSeamMatch);
        gl.uniform2f(u.uSeamPx, Math.max(2, TUNING.lipSeamRefK * 0.5 * (lipThick.up + lipThick.low)), 0.5 * Math.hypot((sx[291] - sx[61]) * W, (sy[291] - sy[61]) * H));
        gl.uniform1f(u.uLipOpacity, lipMat.opacity == null ? 1 : lipMat.opacity);
        gl.uniform1f(u.uLipOverlay, TUNING.lipOverlay ? (lipMat.overlay || 0) : 0);
        gl.uniform1f(u.uMaskBias, Math.log2(Math.max(1, light.blur)));
        gl.uniform1f(u.uLipGlint, TUNING.lipGlint);
        gl.uniform1f(u.uGlintThreshold, TUNING.glintThreshold);
        gl.uniform1f(u.uDiffuseCap, TUNING.diffuseCap);
        gl.uniform1f(u.uSkinRef, TUNING.skinRefLum);
        gl.uniform1f(u.uSpecFill, TUNING.specFill);
        gl.uniform3f(u.uLipColor, light.lipColor[0], light.lipColor[1], light.lipColor[2]);
        gl.uniform3f(u.uSkinColor, light.skinColor[0], light.skinColor[1], light.skinColor[2]);
        const mAx = (sx[291] - sx[61]) * W, mAy = (sy[291] - sy[61]) * H, mLen = Math.hypot(mAx, mAy) || 1;
        gl.uniform4f(u.uLipCenter, ((sx[0] + sx[17]) / 2) * W, ((sy[0] + sy[17]) / 2) * H, mAx / mLen, mAy / mLen);
        gl.uniform1f(u.uCenterHalf, TUNING.lipCenterWidth * mLen);
        gl.uniform2f(u.uLookLip, profileGain(lip, 'lipGradient', 0.85), profileGain(lip, 'lipGloss', 3));
        gl.uniform1f(u.uLookLipColor, profileGain(lip, 'lipColor', 1));
        {
          const rx = mLen * 0.28, ry = Math.max(1, lipThick.low * 0.48), ax = mAx / mLen, ay = mAy / mLen;
          let dnx = -ay, dny = ax;
          if (dny < 0) { dnx = -dnx; dny = -dny; }
          const gs = profileGain(lip, 'lipGloss', 3) > 0 ? lookGlossShift(ax, ay) : [0, 0];
          gl.uniform4f(u.uLookLipLower,
            (sx[14] + sx[17]) * W * 0.5 + ax * gs[0] * rx + dnx * gs[1] * ry,
            (sy[14] + sy[17]) * H * 0.5 + ay * gs[0] * rx + dny * gs[1] * ry, rx, ry);
        }
        const [dPx0, dPx1] = TUNING.lipDetailMouthPx;
        const dSize = clamp01((mLen - dPx0) / (dPx1 - dPx0));
        gl.uniform1f(u.uLipDetail, TUNING.lipDetail * TUNING.lipDetailTilt * dSize * dSize * (3 - 2 * dSize));
        const dGrain = Math.max(light.grain, TUNING.lipDetailGrainMin);
        gl.uniform2f(u.uDetailNoise, TUNING.lipDetailNoise[0] * dGrain, TUNING.lipDetailNoise[1] * dGrain);
        gl.uniform1f(u.uHlSparkle, TUNING.hlSparkle);
        gl.uniform1f(u.uWideDetail, TUNING.wideDetail);
        gl.uniform1f(u.uGlossAniso, TUNING.glossAniso);
        gl.uniform1f(u.uGlossCavity, careAny ? TUNING.careCavity : (lipMat.cavity ?? TUNING.glossCavity));
        // 11-23 finish plan D (MATERIALS glossScale / rimTilt, 1 = as before); a lip oil / balm keeps its own shine
        gl.uniform1f(u.uGlossScale, careAny ? 1 : (lipMat.glossScale ?? 1));
        gl.uniform1f(u.uRimTilt, careAny ? 1 : (lipMat.rimTilt ?? 1));
        gl.uniform1f(u.uTeethOn, TUNING.teeth && outlineOn ? 1 : 0);
        gl.uniform2fv(u.uInner, innerRingPx);
        gl.uniform1f(u.uTeethReach, Math.max(1, TUNING.teethReach * 0.5 * (lipThick.up + lipThick.low)));
        gl.uniform2f(u.uTeethRed, TUNING.teethRed[0], TUNING.teethRed[1]);
        gl.uniform2f(u.uTeethBright, TUNING.teethBright[0], TUNING.teethBright[1]);
        gl.uniform2f(u.uTeethFirm, TUNING.teethFirm[0], TUNING.teethFirm[1]);
        gl.uniform1f(u.uMouthOpen, mouthClosed() ? 0 : 1);
        gl.uniform1f(u.uCenterHl, lip && lip.geometry && lip.geometry.centerHighlight ? clamp(lip.geometry.centerHighlight, 0, 0.5) : 0);
        gl.uniform1f(u.uPaperWhite, TUNING.paperWhite);
        gl.uniform1f(u.uRatioMax, TUNING.ratioMax);
        gl.uniform1f(u.uLipSpecMax, TUNING.lipSpecMax);
        gl.uniform2f(u.uHlKeep, TUNING.hlKeep[0], TUNING.hlKeep[1]);
        gl.uniform1f(u.uLumGainMax, TUNING.lumGainMax);
        gl.uniform1f(u.uCreaseCover, TUNING.creaseCover);
        gl.uniform1f(u.uLipSheen, TUNING.lipSheen);
        // 11-17 v6 (user: 13~17 fps with the eyeshadow alone): when only eye zones are on, the face mesh is drawn through
        // a scissor around the eyes and brows (with room for the crease, outer V, lower lash and lashes), so the large
        // makeup shader runs on that box instead of the whole face. Screen = mirrored video, GL y up. Compare mode keeps
        // its right half (intersection).
        const eyeOnly = !lip && !blush && !hl && !contourZ && !foundZ && !!(eye || liner || mascara || browZ);
        if (eyeOnly && TUNING.eyeScissor) {
          let bx0 = 1, bx1 = 0, by0 = 1, by1 = 0;
          for (const e of EYE_LINES) for (const i of e.upper.concat(e.lower, e.brow)) {
            bx0 = Math.min(bx0, sx[i]); bx1 = Math.max(bx1, sx[i]); by0 = Math.min(by0, sy[i]); by1 = Math.max(by1, sy[i]);
          }
          for (const i of BROWS) { bx0 = Math.min(bx0, sx[i]); bx1 = Math.max(bx1, sx[i]); by0 = Math.min(by0, sy[i]); by1 = Math.max(by1, sy[i]); }
          const padX = TUNING.eyeScissorPad[0] * (bx1 - bx0), padY = TUNING.eyeScissorPad[1] * (by1 - by0);
          let sx0 = Math.max(0, Math.floor(W * (1 - (bx1 + padX)))), sx1 = Math.min(W, Math.ceil(W * (1 - (bx0 - padX))));
          const sy0 = Math.max(0, Math.floor(H * (1 - (by1 + padY)))), sy1 = Math.min(H, Math.ceil(H * (1 - (by0 - padY))));
          if (compare) sx0 = Math.max(sx0, Math.floor(W / 2));
          gl.enable(gl.SCISSOR_TEST);
          gl.scissor(sx0, sy0, Math.max(0, sx1 - sx0), Math.max(0, sy1 - sy0));
        }
        // 12-02 (PERF-AR-01, phone 22-24 fps with one lip): lip zones alone get the same treatment, a scissor around the
        // outer lip line with room for the edge feather and the mouth-corner fade.
        const lipOnly = !!lip && !blush && !eye && !liner && !mascara && !browZ && !hl && !contourZ && !foundZ;
        if (lipOnly && TUNING.lipScissor) {
          let bx0 = 1, bx1 = 0, by0 = 1, by1 = 0;
          for (const i of LIPS_OUTER) { bx0 = Math.min(bx0, sx[i]); bx1 = Math.max(bx1, sx[i]); by0 = Math.min(by0, sy[i]); by1 = Math.max(by1, sy[i]); }
          // Overlip and peak overdraw are shares of the mouth width, so a thin smiling lip keeps a width-based floor too.
          const padX = TUNING.lipScissorPad[0] * (bx1 - bx0);
          const padY = Math.max(TUNING.lipScissorPad[1] * (by1 - by0), (TUNING.lipScissorPad[0] * (bx1 - bx0) * W) / Math.max(1, H));
          let sx0 = Math.max(0, Math.floor(W * (1 - (bx1 + padX)))), sx1 = Math.min(W, Math.ceil(W * (1 - (bx0 - padX))));
          const sy0 = Math.max(0, Math.floor(H * (1 - (by1 + padY)))), sy1 = Math.min(H, Math.ceil(H * (1 - (by0 - padY))));
          if (compare) sx0 = Math.max(sx0, Math.floor(W / 2));
          gl.enable(gl.SCISSOR_TEST);
          gl.scissor(sx0, sy0, Math.max(0, sx1 - sx0), Math.max(0, sy1 - sy0));
        }
        eyeDbg.scissor = eyeOnly && TUNING.eyeScissor ? 1 : lipOnly && TUNING.lipScissor ? 2 : 0;
        gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, idxBuf);
        gl.drawElements(gl.TRIANGLES, FACE_TRIANGLES.length, gl.UNSIGNED_SHORT, 0);
        // The mouth hole too: the outline paints the thin gap of closed lips and leaves an open mouth
        // (teeth) unpainted along the smooth inner curve, not the mesh's straight hole edges.
        gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, mouthBuf);
        gl.drawElements(gl.TRIANGLES, FACE_MOUTH_TRIANGLES.length, gl.UNSIGNED_SHORT, 0);
        // Eye openings: only lashes overhang them.
        if (mascara && eyesOn) {
          gl.uniform1f(u.uEyeHole, 1);
          gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, eyeHoleBuf);
          gl.drawElements(gl.TRIANGLES, EYE_HOLE_TRIANGLES.length, gl.UNSIGNED_SHORT, 0);
        }
        // Forehead cap (foundation only), last so its own attributes do not leak into the mesh draws.
        if (foundZ) {
          gl.uniform1f(u.uEyeHole, 0);
          gl.uniform1f(u.uCap, 1);
          gl.bindBuffer(gl.ARRAY_BUFFER, capPosBuf);
          gl.bufferSubData(gl.ARRAY_BUFFER, 0, capPos);
          gl.bindBuffer(gl.ARRAY_BUFFER, capNrmBuf);
          gl.bufferSubData(gl.ARRAY_BUFFER, 0, capNrm);
          attrib(aPos, capPosBuf, 3);
          attrib(aUv, capUvBuf, 2);
          attrib(aSeg, segCapBuf, 2);
          attrib(aNormal, capNrmBuf, 3);
          if (aLidM >= 0) { gl.disableVertexAttribArray(aLidM); gl.vertexAttrib3f(aLidM, 1, 0, 1); }
          gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, capIdxBuf);
          gl.drawElements(gl.TRIANGLES, capIdx.length, gl.UNSIGNED_SHORT, 0);
          gl.uniform1f(u.uCap, 0);
        }
        // Jawline skirt past the mesh outline (both sides; a turned-away side carries weight 0 and is discarded).
        if (jawShadeOn && foundSkinReady && TUNING.jawSkirt > 0) {
          gl.uniform1f(u.uEyeHole, 0);
          gl.uniform1f(u.uJawCap, 1);
          gl.bindBuffer(gl.ARRAY_BUFFER, jawPosBuf);
          gl.bufferSubData(gl.ARRAY_BUFFER, 0, jawPos);
          gl.bindBuffer(gl.ARRAY_BUFFER, jawNrmBuf);
          gl.bufferSubData(gl.ARRAY_BUFFER, 0, jawNrm);
          gl.bindBuffer(gl.ARRAY_BUFFER, jawUvBuf);
          gl.bufferSubData(gl.ARRAY_BUFFER, 0, jawUv);
          attrib(aPos, jawPosBuf, 3);
          attrib(aUv, jawUvBuf, 2);
          attrib(aSeg, segJawBuf, 2);
          attrib(aNormal, jawNrmBuf, 3);
          if (aLidM >= 0) { gl.disableVertexAttribArray(aLidM); gl.vertexAttrib3f(aLidM, 1, 0, 1); }
          gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, jawIdxBuf);
          gl.drawElements(gl.TRIANGLES, jawIdx.length, gl.UNSIGNED_SHORT, 0);
          gl.uniform1f(u.uJawCap, 0);
        }
        if ((commandZone || checkRestore) && gl.getError() !== gl.NO_ERROR) throw new Error('AR render failed');
        if (checkRestore) return !lip || outlineOn;
        return commandZone === 'lip' ? !!lip && outlineOn : !!makeup[commandZone];
      },
    };
  }

  // ── Debug HUD (double-tap) ───────────────────────────────────────────
  let hudOn = false;
  let lastTap = 0;
  let fps = 0, fpsFrames = 0, fpsAt = 0;
  let wbLocked = false, colorTempK = null, wbTrack = null, wbStartAt = 0;
  function toggleHud() {
    hudOn = !hudOn;
    hud.style.display = hudOn ? 'block' : 'none';
    refreshLightBtn();
    if (!hudOn) overlayCtx.clearRect(0, 0, overlay.width, overlay.height);
  }
  // Debug only (HUD on): a button that flips the candidate-light matching on / off so the lighting can be compared on the
  // phone without a new build. It is a measurement aid; the saved default stays TUNING.lightMatch.
  function refreshLightBtn() {
    lightBtn.style.display = hudOn ? 'block' : 'none';
    lightBtn.textContent = 'lightMatch ' + (TUNING.lightMatch ? 'ON' : 'OFF') + '  (tap)';
    envBtn.style.display = hudOn ? 'block' : 'none';
    envBtn.textContent = 'gloss env ' + (TUNING.glossEnv > 0 ? 'ON' : 'OFF') + '  (tap)';
  }
  for (const ev of ['touchstart', 'touchend', 'touchcancel', 'dblclick']) envBtn.addEventListener(ev, (e) => e.stopPropagation());
  envBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    TUNING.glossEnv = TUNING.glossEnv > 0 ? 0 : GLOSS_ENV_ON;
    refreshLightBtn();
  });
  for (const ev of ['touchstart', 'touchend', 'touchcancel', 'dblclick']) lightBtn.addEventListener(ev, (e) => e.stopPropagation());
  lightBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    TUNING.lightMatch = !TUNING.lightMatch;
    lastSceneAt = -1e9; lastLightAt = 0;   // read the light again right away
    refreshLightBtn();
  });
  // HUD only: landmark outer lip line (white) and camera-measured lip edge (green = trusted,
  // red = not found / outlier). Same size and mirroring as the WebGL canvas, so dots sit on the video.
  function drawLipPoints(W, H) {
    const r = Math.max(1.5, W / 400);
    const dot = (x, y, color) => {
      overlayCtx.fillStyle = color;
      overlayCtx.beginPath(); overlayCtx.arc((1 - x) * W, y * H, r, 0, Math.PI * 2); overlayCtx.fill();
    };
    for (const i of LIPS_OUTER) dot(sx[i], sy[i], 'rgba(255,255,255,0.9)');
    for (let k = 0; k < LIP_RAYS; k++) {
      const e = rayEnds(k), t = lipEdge.t[k];
      dot(e[0] + t * (e[2] - e[0]), e[1] + t * (e[3] - e[1]), lipEdge.conf[k] > 0.5 ? '#3cff6a' : '#ff4040');
    }
  }
  // HUD only: MediaPipe upper-lid polyline + indices (and lower lid dashed). Drawn with eyeliner off.
  // Same overlay space as drawLipPoints. Landmark points, not the fitted lash line.
  function drawEyeLinePoints(W, H) {
    const r = Math.max(2, W / 320);
    const fs = Math.max(10, Math.round(W / 55));
    const lw = Math.max(1.5, W / 400);
    const toScreen = (i) => [(1 - sx[i]) * W, sy[i] * H];
    overlayCtx.font = 'bold ' + fs + 'px sans-serif';
    overlayCtx.textAlign = 'center';
    overlayCtx.textBaseline = 'top';
    overlayCtx.lineJoin = 'round';
    overlayCtx.lineCap = 'round';
    for (const e of EYE_LINES) {
      const up = e.upper.map(toScreen);
      overlayCtx.strokeStyle = 'rgba(94,232,255,0.95)';
      overlayCtx.lineWidth = lw;
      overlayCtx.setLineDash([]);
      overlayCtx.beginPath();
      up.forEach((q, k) => { if (k) overlayCtx.lineTo(q[0], q[1]); else overlayCtx.moveTo(q[0], q[1]); });
      overlayCtx.stroke();
      overlayCtx.strokeStyle = 'rgba(255,180,80,0.75)';
      overlayCtx.lineWidth = lw * 0.8;
      overlayCtx.setLineDash([lw * 3, lw * 2]);
      overlayCtx.beginPath();
      e.lower.map(toScreen).forEach((q, k) => { if (k) overlayCtx.lineTo(q[0], q[1]); else overlayCtx.moveTo(q[0], q[1]); });
      overlayCtx.stroke();
      overlayCtx.setLineDash([]);
      overlayCtx.lineWidth = Math.max(2, W / 400);
      for (let k = 0; k < e.upper.length; k++) {
        const i = e.upper[k], q = up[k];
        overlayCtx.fillStyle = '#5ee8ff';
        overlayCtx.beginPath(); overlayCtx.arc(q[0], q[1], r, 0, Math.PI * 2); overlayCtx.fill();
        overlayCtx.strokeStyle = 'rgba(0,0,0,0.7)';
        overlayCtx.strokeText(String(i), q[0], q[1] + r + 1);
        overlayCtx.fillStyle = '#5ee8ff';
        overlayCtx.fillText(String(i), q[0], q[1] + r + 1);
      }
    }
  }
  // ── Drawing guide: dashed lines on the live face (AR_SPEC 6-5-11) ──
  // Computed from the filtered landmarks every frame, so the lines follow the face. Points are in the
  // same mirrored screen space as the WebGL canvas; text is drawn upright.
  const NOSE_WING = [129, 358];
  const EYE_CORNERS = [{ inner: 133, outer: 33, iris: 468 }, { inner: 362, outer: 263, iris: 473 }];
  function vsub(a, b) { return [a[0] - b[0], a[1] - b[1]]; }
  function vadd(a, b) { return [a[0] + b[0], a[1] + b[1]]; }
  function vmul(a, k) { return [a[0] * k, a[1] * k]; }
  function vunit(a) { const n = Math.hypot(a[0], a[1]) || 1; return [a[0] / n, a[1] / n]; }
  function drawGuide(W, H) {
    const ctx = overlayCtx;
    const P = (i) => [(1 - sx[i]) * W, sy[i] * H];
    const lw = Math.max(2, W / 260);
    const WHITE = 'rgba(255,255,255,0.95)', WARM = '#ffb347', PINK = '#ff7aa8';
    ctx.save();
    ctx.lineWidth = lw; ctx.lineCap = 'round'; ctx.lineJoin = 'round';
    ctx.shadowColor = 'rgba(0,0,0,0.55)'; ctx.shadowBlur = lw * 2;
    const path = (pts, color, dashed, close) => {
      ctx.setLineDash(dashed ? [lw * 3.2, lw * 2.4] : []);
      ctx.strokeStyle = color;
      ctx.beginPath();
      pts.forEach((q, i) => { if (i) ctx.lineTo(q[0], q[1]); else ctx.moveTo(q[0], q[1]); });
      if (close) ctx.closePath();
      ctx.stroke();
    };
    const arrow = (from, to, color) => {
      path([from, to], color, false, false);
      const d = vunit(vsub(to, from)), n = [-d[1], d[0]], h = lw * 3.6;
      path([vadd(to, vadd(vmul(d, -h), vmul(n, h * 0.6))), to, vadd(to, vadd(vmul(d, -h), vmul(n, -h * 0.6)))], color, false, false);
    };
    const dot = (q, color) => { ctx.fillStyle = color; ctx.beginPath(); ctx.arc(q[0], q[1], lw * 1.8, 0, Math.PI * 2); ctx.fill(); };
    const label = (text, q, color) => {
      ctx.setLineDash([]);
      ctx.font = 'bold ' + Math.round(W / 30) + 'px sans-serif';
      ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
      ctx.lineWidth = lw * 1.6; ctx.strokeStyle = 'rgba(0,0,0,0.6)'; ctx.strokeText(text, q[0], q[1]);
      ctx.fillStyle = color; ctx.fillText(text, q[0], q[1]);
      ctx.lineWidth = lw;
    };
    const step = guide.step;

    for (let k = 0; k < 2; k++) {
      const ids = EYE_CORNERS[k], eye = EYES[k];
      const inner = P(ids.inner), outer = P(ids.outer);
      const lidRaw = eye.lid.map(P);
      // Outer corner first, so index 0 is the tail side on both eyes.
      const lid = dist(lidRaw[0], outer) <= dist(lidRaw[lidRaw.length - 1], outer) ? lidRaw : lidRaw.slice().reverse();
      const mid = Math.floor(lid.length / 2);
      const browMid = P(eye.brow[2]);
      const eyeW = dist(inner, outer);
      const axis = vunit(vsub(outer, inner));
      let up = vsub(browMid, lid[mid]);
      up = vunit(vsub(up, vmul(axis, up[0] * axis[0] + up[1] * axis[1])));

      if (step === 'eyebrow') {
        // Classic three lines from the nose wing: through the inner eye corner (start), the pupil
        // (highest point) and the outer corner (end), carried up to the brow.
        const wing = P(NOSE_WING[k]);
        const browLow = eye.brow.map(P);
        const startY = P(eye.brow[4])[1], peakY = Math.min.apply(null, browLow.map((q) => q[1])), endY = P(eye.brow[0])[1];
        const carry = (through, y) => {
          const dy = through[1] - wing[1];
          const t = Math.abs(dy) < 1e-3 ? 1 : (y - wing[1]) / dy;
          return vadd(wing, vmul(vsub(through, wing), t));
        };
        const marks = [carry(inner, startY), carry(P(ids.iris), peakY), carry(outer, endY)];
        marks.forEach((m, i) => { path([wing, m], WHITE, true, false); dot(m, PINK); label(String(i + 1), vadd(m, vmul(up, eyeW * 0.28)), WHITE); });
        path([marks[0], marks[1], marks[2]], PINK, true, false);
      } else if (step === 'eyeshadow') {
        // Base: the whole lid up to the crease. Shade: the outer third, in a warmer line.
        // Lens shape: the crease rises from both corners and peaks over the middle of the lid.
        const crease = lid.map((q, i) => vadd(q, vmul(up, eyeW * 0.4 * Math.sin((Math.PI * i) / (lid.length - 1)))));
        path(lid.concat(crease.slice().reverse()), WHITE, true, true);
        const n3 = Math.max(3, Math.round(lid.length * 0.45));
        path(lid.slice(0, n3).concat(crease.slice(0, n3).reverse()), WARM, true, true);
      } else if (step === 'eyeliner') {
        const style = String(guide.style || 'classic_winged');
        const theta = ((Number(guide.angle) || 15) * Math.PI) / 180;
        const len = clamp(Number(guide.length) || 0.18, 0.05, 0.6) * eyeW;
        const dir = vadd(vmul(axis, Math.cos(theta)), vmul(up, Math.sin(theta)));
        const tip = vadd(outer, vmul(dir, len));
        if (style === 'tightline') {
          // Fill between the lashes: dots on the lid landmarks, then a thin short tail.
          lid.forEach((q, i) => { if (i % 2 === 0) dot(q, WHITE); });
          path([outer, tip], WARM, false, false);
          arrow(outer, tip, WARM);
        } else if (style === 'puppy') {
          // Follow the lid, then a soft drop at the outer corner (angle is negative).
          path(lid.slice().reverse(), WHITE, true, false);
          arrow(outer, tip, WARM);
          arrow(lerp(inner, outer, 0.35), lerp(inner, outer, 0.85), WHITE);
          label(Math.round(Number(guide.angle) || -8) + String.fromCharCode(176), vadd(tip, vmul(up, -eyeW * 0.18)), WARM);
        } else {
          path(lid.slice().reverse(), WHITE, true, false);
          path([outer, vadd(outer, vmul(axis, len * 1.25))], 'rgba(255,255,255,0.55)', true, false);
          arrow(outer, tip, WARM);
          // Drawing direction: from the inner corner toward the tail, drawn just above the lid.
          arrow(vadd(lerp(inner, outer, 0.25), vmul(up, eyeW * 0.4)), vadd(lerp(inner, outer, 0.72), vmul(up, eyeW * 0.4)), WHITE);
          label(Math.round(Number(guide.angle) || 15) + String.fromCharCode(176), vadd(tip, vmul(up, eyeW * 0.22)), WARM);
        }
      }
    }

    if (step === 'lip') {
      path(LIPS_OUTER.map(P), WHITE, true, true);
      path(LIPS_INNER.map(P), 'rgba(255,255,255,0.6)', true, true);
      // Fill from the outer line inward, staying on the lip (toward the inner line, not into the mouth).
      for (const i of [2, 4, 6, 8, 12, 14, 16, 18]) {
        const o = P(LIPS_OUTER[i]);
        arrow(o, lerp(o, P(LIPS_INNER[i]), 0.8), WARM);
      }
    }
    ctx.restore();
  }
  // One pass per frame on the overlay canvas: HUD points, then the guide.
  function drawOverlay(W, H) {
    if (overlay.width !== W || overlay.height !== H) { overlay.width = W; overlay.height = H; }
    overlayCtx.clearRect(0, 0, W, H);
    if (!hasFace) return;
    if (hudOn) { drawLipPoints(W, H); drawEyeLinePoints(W, H); }
    if (guide) drawGuide(W, H);
  }
  let viewZoom = 1;
  let pinchStartZoom = 1;
  let pinchStartDist = 0;
  let pinching = false;
  let pinchUsed = false;
  function pinchDist(touches) {
    return Math.hypot(touches[0].clientX - touches[1].clientX, touches[0].clientY - touches[1].clientY);
  }
  function applyViewZoom() {
    const t = viewZoom <= 1.001 ? 'none' : ('scale(' + viewZoom + ')');
    canvas.style.transform = t;
    overlay.style.transform = t;
  }
  document.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 2) return;
    pinching = true;
    pinchUsed = true;
    pinchStartDist = Math.max(1, pinchDist(e.touches));
    pinchStartZoom = viewZoom;
    e.preventDefault();
  }, { passive: false });
  document.addEventListener('touchmove', (e) => {
    if (!pinching || e.touches.length !== 2) return;
    e.preventDefault();
    const d = Math.max(1, pinchDist(e.touches));
    viewZoom = clamp(pinchStartZoom * (d / pinchStartDist), TUNING.zoomMin, TUNING.zoomMax);
    applyViewZoom();
  }, { passive: false });
  function onPinchEnd(e) {
    if (e.touches.length < 2) pinching = false;
    if (pinchUsed) {
      if (e.touches.length === 0) pinchUsed = false;
      lastTap = 0;
      return;
    }
    const t = Date.now();
    if (t - lastTap < 300) toggleHud();
    lastTap = t;
  }
  document.addEventListener('touchend', onPinchEnd);
  document.addEventListener('touchcancel', onPinchEnd);
  document.addEventListener('dblclick', toggleHud);
  function faceHud() {
    if (!TUNING.shadePersonalize) return 'default (personalize off)';
    return 'hl ' + hlLayoutHud + '  ' + faceFitStatus + ' ' + (faceFitState ? faceFitState.shape + ' ' + faceFitState.conf.toFixed(2) + ' in ' + (faceFitMs / 1000).toFixed(1) + 's/' + faceFitUsed + 'f' : 'measuring ' + (faceFitAcc ? faceFitAcc.n + '/' + TUNING.faceFitFrames + ' rej ' + faceFitAcc.rejected : '-'));
  }
  function shadeHud() {
    const i = renderer && renderer.shadeInfo ? renderer.shadeInfo() : null;
    if (!i) return '-';
    const j = i.job || {};
    return i.phase + (i.xfade ? ' xfade ' + i.mix.toFixed(2) : ' stepped') + ' job ' + (j.running || (j.last ? j.last.label + ' ' + j.last.ms.toFixed(0) + 'ms/' + j.last.steps + ' worst ' + j.last.maxStep.toFixed(1) : 'idle')) + (j.defaultReady ? '' : ' (default building)');
  }
  function updateHud() {
    if (!hudOn) return;
    const f = (v) => v.toFixed(2);
    hud.textContent = [
      lowHud(),
      expHud(),
      'fps ' + fps + '  detect ' + detectMs.toFixed(1) + 'ms ' + (shapesOn ? 'bs on' : 'bs off') + ' seg ' + foundSegMs.toFixed(0) + 'ms x' + segPerSec + ' (light ' + segLightPerSec + ', ' + segDelegateUsed + (segWorker.ready ? ' err ' + segWorker.errors + (segmentBusy ? ' busy' : '') : '') + ')' + (faceSpeed < TUNING.faceStillSpeed && sceneChange < TUNING.sceneStillDiff ? ' still' : '') + '  ' + (renderer ? renderer.name : '-') + '  face ' + landmarkerDelegate + '  zoom ' + viewZoom.toFixed(2) + 'x',
      'light rgb ' + light.color.map(f).join(' ') + '  conf ' + f(light.colorConf),
      'bg ' + f(light.bgFraction) + '  seg ' + (segmenter ? 'on' : 'off') + (TUNING.lightColorEdge ? '  edge w ' + f(light.colorEdgeW) : ''),
      'found ' + (makeup.foundation ? 'on ' + makeup.foundation.hex + ' ' + f(makeup.foundation.intensity || 0) : 'off') + '  mask ' + (foundSkinReady ? 'ready' : 'none') + '  skin cat ' + f(foundSkinStat.cat) + ' prob ' + f(foundSkinStat.prob) + '  lower floor ' + f(foundSkinReady ? TUNING.foundLowerFloor * foundOcc : 0) + '  seg call ' + foundSegMs.toFixed(0) + 'ms',
      'jaw ' + (makeup.contour ? 'shade ' + faceHud() + '  mask ' + shadeHud() + '  floor L ' + f(jawOcc[0]) + ' R ' + f(jawOcc[1]) + '  yaw ' + f((sz[234] - sz[454]) / Math.max(1e-4, Math.abs(sx[234] - sx[454]))) + (TUNING.contourDebug ? '  debug' : '') : 'off'),
      (guardErrors || renderErrors ? 'ERR guard ' + guardErrors + ' (' + guardLast + ')  render ' + renderErrors + ' (' + renderErrLast + ')' : 'err none'),
      'eye build ' + EYE_HUD_BUILD + '  liner ' + eyeDbg.liner + '  mascara ' + eyeDbg.mascara + ' lash ' + eyeDbg.lashes + ' shrink ' + (eyeDbg.lashShrink || 1).toFixed(2) + ' n ' + (eyeDbg.lashStrands || 0) + '  blink ' + (Number.isNaN(blink[0]) ? '-' : blink[0].toFixed(2) + '/' + blink[1].toFixed(2)) + '  a0 ' + alphaZeroColor + '  canvas ' + (eyeDbg.on ? eyeDbg.cw + 'x' + eyeDbg.ch : 'off'),
      'occ ' + (TUNING.makeupOcclusion ? 'on lip ' + f(occGate.lip) + ' eye ' + f(occGate.eye) + ' cheek ' + f(occGate.cheek) : 'off'),
      'dir ' + light.dir.map(f).join(' ') + '  conf ' + f(light.dirConf) + (TUNING.lightMatch ? '  match r2 ' + f(light.matchR2) : '  fit'),
      'light ms ' + lightMs.toFixed(1) + (TUNING.lightDirGlide ? '  glide on' : '') + (TUNING.lightModel === 'sh9' ? '  sh9 ' + (light.shUsed ? 'fit' : 'linear') : ''),
      'strength ' + f(light.strength) + '  lip ' + f(light.lipMeanLum) + '  skin ' + f(light.skinMeanLum),
      'mouth gap ' + f(Math.hypot(sx[13] - sx[14], sy[13] - sy[14]) / Math.max(1e-4, Math.hypot(sx[61] - sx[291], sy[61] - sy[291]))) + (mouthClosed() ? ' closed' : ' open'),
      'lip thick up ' + lipThick.up.toFixed(1) + 'px low ' + lipThick.low.toFixed(1) + 'px  /w ' + f(lipThick.upRatio) + ' ' + f(lipThick.lowRatio),
      'thick base ' + (lipThick.upBase ? f(lipThick.upBase) + ' ' + f(lipThick.lowBase) + '  now/base ' + f(lipThick.upRatio / lipThick.upBase) + ' ' + f(lipThick.lowRatio / lipThick.lowBase) : '- (close mouth, face front)'),
      'edge ' + (TUNING.lipEdgePx * lipThick.uvScale).toFixed(1) + 'px  band ' + (TUNING.lipBandPx * lipThick.uvScale).toFixed(1) + 'px  (share of up ' + f(TUNING.lipEdgePx * lipThick.uvScale / Math.max(1e-4, lipThick.up)) + ')',
      'real edge / landmark  up ' + f(lipEdge.up) + '  low ' + f(lipEdge.low) + (lipEdge.samples ? '' : '  (no lip/skin contrast)'),
      'lip inner ' + (TUNING.lipInnerMeasure ? (mouthClosed() ? 'closed' : 'inset ' + f(Array.from(lipInner.t).reduce((s, v, j) => s + (lipInner.conf[j] >= 0.5 ? v : 0), 0) / Math.max(1, Array.from(lipInner.conf).filter((c) => c >= 0.5).length)) + ' rays ' + Array.from(lipInner.conf).filter((c) => c >= 0.5).length) : 'off') + '  teeth guard ' + (TUNING.lipTeethGuard ? 'on' : 'off') + '  edge pull ' + (TUNING.lipEdgePull ? 'on' : 'off'),
      'lip outline ' + outlineCanvas.width + 'x' + outlineCanvas.height + '  form reach ' + (TUNING.formReach * 0.5 * (lipThick.up + lipThick.low)).toFixed(1) + 'px',
      'lip up/low ' + f(light.lipUpLow),
      'lip care ' + (makeup.lipCare && makeup.lipCare.care ? makeup.lipCare.care.kind + (makeup.lip ? ' over colour' : ' alone') + '  tint ' + f(makeup.lipCare.care.tint) + (makeup.lip ? '' : '  colour cov ' + f(lipCoverage(makeup.lipCare, null))) : 'no'),
      'lip rgb ' + light.lipColor.map(f).join(' ') + '  red lip ' + f(light.lipRed) + '  skin ' + f(light.skinRed) + '  grain ' + f(light.grain) + '  blur ' + f(light.blur),
      'lid fit  eye33 ' + lidHud[0] + '  eye263 ' + lidHud[1] + '  ' + lidFitMs.toFixed(1) + 'ms',
      'lid sparkle ' + (TUNING.lidSparkle ? 'on' : 'off') + '  px/cell shimmer ' + (lidSparkle.pxPerUv / TUNING.lidShimmerScale).toFixed(1) + ' glitter ' + (lidSparkle.pxPerUv / TUNING.lidGlitterScale).toFixed(1) + '  open ' + f(lidSparkle.open),
      'wb ' + (wbLocked ? 'locked' : 'auto') + (colorTempK ? '  ' + colorTempK + 'K' : '') + '  ' + wbInfo.result + (wbInfo.modes ? ' [' + wbInfo.modes + ']' : '') + (wbInfo.ct ? ' ct ' + wbInfo.ct : '') + (wbInfo.exp ? ' exp [' + wbInfo.exp + ']' : '') + (wbInfo.expTime ? ' t ' + wbInfo.expTime : '') + (wbInfo.iso ? ' iso ' + wbInfo.iso : ''),
      camHud(),
      perfHud(),
      // skin = the measured skin brightness, exposure / pearl = what the makeup would get now (the drawn values glide toward these)
      'expo ref ' + (expRef.n ? expRef.skin.toFixed(3) : '-') + ' skin ' + light.skinMeanLum.toFixed(3) + ' exposure ' + exposureFor(light.skinMeanLum).toFixed(2) + ' pearl ' + pearlExposure(light.skinMeanLum).toFixed(2),
      // 6-2a (measure only): bare-skin red / blue now over this session's settled reference; > 1 warmer, < 1 cooler. trusted = the held light colour.
      'skinrb ' + (expRef.rb ? (light.skinColor[0] / Math.max(1e-4, light.skinColor[2]) / expRef.rb).toFixed(2) + ' (ref ' + expRef.rb.toFixed(2) + ')' : '-') + '  trusted ' + (light.trusted ? light.trusted.map((v) => v.toFixed(2)).join(' ') : '-') + '  rawRb ' + light.rawRb.toFixed(2),
      'tone black ' + envM.tone.black.toFixed(0) + ' mid ' + envM.tone.mid.toFixed(0) + ' white ' + envM.tone.white.toFixed(0) + ' hl ' + (100 * envM.tone.hl).toFixed(1) + '% shadow ' + (100 * envM.tone.shadow).toFixed(1) + '% key ' + envM.tone.key.toFixed(3) + ' dr ' + envM.tone.dr.toFixed(1) + ' gamma ' + envM.tone.gamma.toFixed(2),
      'env ' + (envPrimary() || 'ok') + '  on ' + (ENV_GROUPS.flat().filter((id) => envState.on[id]).join(',') || '-') + '  bg/face ' + f(envM.bgLum / Math.max(1e-4, envM.faceLum)) + ' frame ' + f(envM.frameLum) + ' lr ' + f(envM.lr) + ' rb ' + f(envM.rb) + ' gm ' + f(envM.gm) + ' yaw ' + envM.yaw.toFixed(0) + ' pitch ' + envM.pitch.toFixed(0) + ' eye ' + envM.eyePx.toFixed(0) + 'px ' + f(envM.eyeFrac) + ' grain ' + light.grain.toFixed(3) + ' grainN ' + (light.grain * Math.sqrt(Math.max(1e-4, light.skinMeanLum))).toFixed(4) + ' blur ' + f(light.blur) + ' spd ' + f(faceSpeed) + (envM.out ? ' out ' + envM.outIds.join('/') : '') + (performance.now() < envState.camHoldUntil ? ' camhold' : ''),
    ].join(NL);
  }

  // ── Face worker (12-02, PERF-AR-01) ──────────────────────────────────
  // Galaxy Z Flip6, Expo Go: the face landmarker held the page 32-41 ms per frame on the main thread, so the page could not
  // pass 24 fps even with no makeup on (18 fps). The landmarker runs in a worker (GPU on an OffscreenCanvas) instead:
  // each new camera frame is copied twice (createImageBitmap, ~1.3 ms), one copy goes to the worker, and when its landmarks
  // come back the other copy is drawn with them (same frame, no makeup lag behind the image). The next frame goes to the
  // worker before this one is drawn, so detection and drawing overlap. Any failure falls back to main-thread detection.
  // Only camera frames go to the worker (same page, no network); it downloads the same MediaPipe files as the page.
  // One source for both workers: kind 'face' (FaceLandmarker) or 'seg' (selfie multiclass ImageSegmenter; the category mask
  // and, when asked, the face-skin confidence come back as plain arrays).
  const FACE_WORKER_SRC = [
    'let lm = null, seg = null, conf = true;',
    'self.onmessage = async (e) => {',
    '  const d = e.data;',
    '  if (d.init) {',
    '    try {',
    '      const vision = await import(d.bundle);',
    '      const files = await vision.FilesetResolver.forVisionTasks(d.wasm);',
    "      const base = { baseOptions: { modelAssetPath: d.model, delegate: d.delegate || 'GPU' }, runningMode: 'VIDEO' };",
    "      if ((d.delegate || 'GPU') === 'GPU') base.canvas = new OffscreenCanvas(1, 1);",
    "      if (d.kind === 'seg') {",
    '        seg = await vision.ImageSegmenter.createFromOptions(files, Object.assign(base, { outputCategoryMask: true, outputConfidenceMasks: true }));',
    '      } else {',
    '        lm = await vision.FaceLandmarker.createFromOptions(files, Object.assign(base, {',
    '          numFaces: 1, outputFaceBlendshapes: true, minFaceDetectionConfidence: 0.5, minTrackingConfidence: 0.5,',
    '        }));',
    '      }',
    '      self.postMessage({ ready: true });',
    '    } catch (err) { self.postMessage({ error: String((err && err.message) || err) }); }',
    '    return;',
    '  }',
    '  const t0 = performance.now();',
    '  if (seg) {',
    '    const out = { id: d.id };',
    '    const moved = [];',
    '    try {',
    '      if (d.conf !== conf) { await seg.setOptions({ outputConfidenceMasks: d.conf }); conf = d.conf; }',
    '      seg.segmentForVideo(d.bitmap, d.ts, (r) => {',
    '        const m = r.categoryMask;',
    '        if (!m) return;',
    '        out.w = m.width; out.h = m.height; out.cat = m.getAsUint8Array().slice(); moved.push(out.cat.buffer);',
    '        const c = r.confidenceMasks && r.confidenceMasks[3];',
    '        if (c) { out.cw = c.width; out.prob = c.getAsFloat32Array().slice(); moved.push(out.prob.buffer); }',
    '      });',
    '    } catch (err) { out.error = String((err && err.message) || err); }',
    '    try { d.bitmap.close(); } catch (err) { /* already closed */ }',
    '    out.ms = performance.now() - t0;',
    '    self.postMessage(out, moved);',
    '    return;',
    '  }',
    '  if (d.options) { try { await lm.setOptions(d.options); } catch (err) { /* keep the previous outputs */ } }',
    '  const out = { id: d.id, faceLandmarks: [], faceBlendshapes: [] };',
    '  try {',
    '    const r = lm.detectForVideo(d.bitmap, d.ts);',
    '    out.faceLandmarks = r.faceLandmarks || []; out.faceBlendshapes = r.faceBlendshapes || [];',
    '  } catch (err) { out.error = String((err && err.message) || err); }',
    '  try { d.bitmap.close(); } catch (err) { /* already closed */ }',
    '  out.ms = performance.now() - t0;',
    '  self.postMessage(out);',
    '};',
  ].join(NL);
  const faceWorker = { w: null, ready: false, busy: false, sentAt: 0, fresh: false, capT: 0, id: 0, lastTs: 0, frames: new Map(), result: null, options: null, errors: 0 };
  function faceWorkerSupported() {
    return TUNING.faceWorker && typeof Worker === 'function' && typeof OffscreenCanvas === 'function' &&
      typeof createImageBitmap === 'function' && typeof video.requestVideoFrameCallback === 'function';
  }
  // The landmarker interface processFrame uses, answered from the worker's latest result.
  function faceWorkerLandmarker() {
    return {
      lastMs: 0,
      setOptions(o) { faceWorker.options = Object.assign(faceWorker.options || {}, o); },
      detectForVideo() { return faceWorker.result || { faceLandmarks: [] }; },
      close() { stopFaceWorker(); },
    };
  }
  function stopFaceWorker() {
    try { if (faceWorker.w) faceWorker.w.terminate(); } catch (e) { /* already gone */ }
    faceWorker.w = null; faceWorker.ready = false; faceWorker.busy = false;
    faceWorker.frames.forEach((f) => { try { f.keep.close(); } catch (e) { /* already closed */ } });
    faceWorker.frames.clear();
  }
  async function spawnVisionWorker(kind, model, bundleUrl, wasmUrl, delegate) {
    let w;
    // A classic worker: MediaPipe loads its wasm loader with importScripts, which a module worker does not have
    // ("ModuleFactory not set"); the bundle itself comes in through import().
    try { w = new Worker(URL.createObjectURL(new Blob([FACE_WORKER_SRC], { type: 'text/javascript' }))); }
    catch (e) { return null; }
    const ok = await new Promise((res) => {
      const timer = setTimeout(() => res(false), TUNING.faceWorkerInitMs);
      w.onmessage = (e) => { if (e.data && (e.data.ready || e.data.error)) { clearTimeout(timer); res(!!e.data.ready); } };
      w.onerror = () => { clearTimeout(timer); res(false); };
      w.postMessage({ init: true, kind, bundle: bundleUrl, wasm: wasmUrl, model, delegate: delegate || 'GPU' });
    });
    if (!ok) { try { w.terminate(); } catch (e) { /* already gone */ } return null; }
    return w;
  }
  async function startFaceWorker(bundleUrl, wasmUrl) {
    const w = await spawnVisionWorker('face', MODEL_URL, bundleUrl, wasmUrl);
    if (!w) return null;
    faceWorker.w = w;
    w.onmessage = onFaceWorkerResult;
    w.onerror = () => { faceWorker.busy = false; faceWorker.errors++; };
    faceWorker.ready = true;
    return faceWorkerLandmarker();
  }
  // Segmenter worker (12-02, PERF-AR-01): with the face in its worker, one segmentation call (110-140 ms on a Flip6) was the
  // rest of what held the page (19-21 fps with a lip on). runSegmenter hands its result callback here instead; the callback
  // gets the same shape (categoryMask / confidenceMasks[3] with width, height and the array getters) a bit later.
  const segWorker = { w: null, ready: false, id: 0, lastTs: 0, sentAt: 0, pending: null, errors: 0 };
  async function startSegWorker(bundleUrl, wasmUrl) {
    const w = await spawnVisionWorker('seg', SEG_MODEL_URL, bundleUrl, wasmUrl, TUNING.segWorkerDelegate);
    if (!w) return null;
    segWorker.w = w;
    w.onmessage = onSegWorkerResult;
    w.onerror = () => { segmentBusy = false; segWorker.pending = null; segWorker.errors++; };
    segWorker.ready = true;
    // runSegmenter only checks that a segmenter exists; this one closes the worker.
    return { close() { stopSegWorker(); } };
  }
  function stopSegWorker() {
    try { if (segWorker.w) segWorker.w.terminate(); } catch (e) { /* already gone */ }
    segWorker.w = null; segWorker.ready = false; segWorker.pending = null;
  }
  function sendSegWorker(onResult) {
    const id = ++segWorker.id;
    const ts = Math.max(Math.round(performance.now()), segWorker.lastTs + 1);
    segWorker.lastTs = ts;
    segWorker.sentAt = performance.now();
    // The worker segments the frame these landmarks belong to (frameSrc with the face worker; the copy is taken now,
    // before processFrame's caller closes it) and the result is applied against them, not against where the face is
    // by the time it comes back (AR-VIDEO-01: foundation in patches while the head moved).
    const pose = hasFace ? poseSnapshot() : null;
    let copy;
    try { copy = createImageBitmap(frameSrc || video); } catch (e) { copy = createImageBitmap(video); }
    copy.then((bitmap) => {
      if (!segWorker.w) { bitmap.close(); segmentBusy = false; return; }
      segWorker.pending = { id, onResult, pose };
      segWorker.w.postMessage({ id, bitmap, ts, conf: segWantsConfidence() }, [bitmap]);
    }).catch(() => { segmentBusy = false; segWorker.errors++; });
  }
  function onSegWorkerResult(e) {
    const d = e.data || {};
    const p = segWorker.pending;
    if (!p || p.id !== d.id) return;
    segWorker.pending = null;
    // Worker time (HUD "seg"): the page itself no longer stands still for it.
    foundSegMs = foundSegMs ? foundSegMs + 0.2 * ((d.ms || 0) - foundSegMs) : d.ms || 0;
    if (d.error || !d.cat) { segmentBusy = false; segWorker.errors++; return; }
    const categoryMask = { width: d.w, height: d.h, getAsUint8Array: () => d.cat };
    const confidenceMasks = d.prob ? [null, null, null, { width: d.cw, height: d.h, getAsFloat32Array: () => d.prob }] : undefined;
    segPose = p.pose || null;
    try { p.onResult({ categoryMask, confidenceMasks }); } catch (err) { segmentBusy = false; } finally { segPose = null; }
  }
  function kickFaceWorker() {
    if (!faceWorker.ready || faceWorker.busy || !faceWorker.fresh || video.readyState < 2) return;
    faceWorker.busy = true;
    faceWorker.sentAt = performance.now();
    faceWorker.fresh = false;
    const id = ++faceWorker.id, cap = faceWorker.capT;
    const ts = Math.max(Math.round(performance.now()), faceWorker.lastTs + 1);
    faceWorker.lastTs = ts;
    Promise.all([createImageBitmap(video), createImageBitmap(video)]).then(([send, keep]) => {
      if (!faceWorker.w) { send.close(); keep.close(); return; }
      faceWorker.frames.set(id, { keep, cap });
      const msg = { id, bitmap: send, ts };
      if (faceWorker.options) { msg.options = faceWorker.options; faceWorker.options = null; }
      faceWorker.w.postMessage(msg, [send]);
    }).catch(() => { faceWorker.busy = false; faceWorker.errors++; });
  }
  function onFaceWorkerResult(e) {
    const d = e.data || {};
    const f = faceWorker.frames.get(d.id);
    faceWorker.frames.delete(d.id);
    faceWorker.busy = false;
    if (d.error) faceWorker.errors++;
    kickFaceWorker();   // the next camera frame goes to the worker while this one is drawn
    if (!f) return;
    faceWorker.result = { faceLandmarks: d.faceLandmarks || [], faceBlendshapes: d.faceBlendshapes || [] };
    if (landmarker) landmarker.lastMs = d.ms;
    frameSrc = f.keep;
    const t0 = performance.now();
    try { processFrame(t0); } finally {
      frameSrc = null;
      try { f.keep.close(); } catch (err) { /* already closed */ }
    }
    perfFrame(t0, f.cap, 'cap');
  }

  // ── Main loop ────────────────────────────────────────────────────────
  // Runs once per new camera frame: upload → detect on that frame → draw.
  function deferLookSceneForSkin(now, settling) {
    // Spread scene sampling and a due skin mask across frames, including while the face moves.
    // When lighting needs its own mask, the existing sample path shares a single inference.
    return !lookSceneDeferred && !settling && !lightSegDue(now) &&
      segmenter && !segmentBusy && foundSkinReady && wantSkinMask() && now - lastFoundSegAt > skinSegGap();
  }
  function processFrame(now) {
    if (video.readyState < 2) return;
    const W = video.videoWidth, H = video.videoHeight;
    if (!W || !H) return;
    if (renderer.lost) {
      if (pendingRender || pendingRestore) {
        post(Object.assign({ type: pendingRestore ? 'restore_result' : 'render_result', status: 'failed' }, pendingRestore || pendingRender));
        pendingRender = null; pendingRestore = null;
      }
      setStatus('unavailable', 'webgl context lost'); return;
    }
    try { renderer.upload(); } catch (e) {
      if (pendingRender || pendingRestore) {
        post(Object.assign({ type: pendingRestore ? 'restore_result' : 'render_result', status: 'failed' }, pendingRestore || pendingRender));
        pendingRender = null; pendingRestore = null;
      }
      return;
    }

    let faceThisFrame = false;
    if (landmarker) {
      try {
        // Blendshapes only while a mascara is on (they drive the lash closing and nothing else): a look without
        // mascara skips that output. The HUD shows the detect time with it on / off.
        const wantShapes = !!makeup.mascara;
        if (wantShapes !== shapesOn && typeof landmarker.setOptions === 'function') {
          try { landmarker.setOptions({ outputFaceBlendshapes: wantShapes }); shapesOn = wantShapes; } catch (e) { shapesOn = wantShapes; }
        }
        const t0 = performance.now();
        const result = landmarker.detectForVideo(video, now);
        // HUD: what the landmarker (with blendshapes) costs per frame; the face worker reports its own time.
        const dMs = typeof landmarker.lastMs === 'number' ? landmarker.lastMs : performance.now() - t0;
        detectMs += (dMs - detectMs) * 0.1;
        const face = result.faceLandmarks && result.faceLandmarks[0];
        if (face) {
          readBlink(result, now / 1000);
          filterLandmarks(face, now / 1000, W, H);
          faceThisFrame = true;
          hasFace = true;
          lastFaceAt = now;
          setStatus('tracking');
          if (poseEnabled) postPoseHint(face, W, H, now);
        } else if (now - lastFaceAt > 700) {
          hasFace = false;
          lipThick.upBase = 0; lipThick.lowBase = 0;
          lipEdge.samples = 0; lipEdge.conf.fill(0);
          lipGrowSm.fill(-1);
          lookGloss.n = 0; lookGloss.bx = 0; lookGloss.by = 0; lookGloss.sx = 0; lookGloss.sy = 0;
          filterReady = false;
          resetLidFit();
          shownLight.t = 0;
          clearPoseHint();
          setStatus('no-face');
          if (lastLightHint) { lastLightHint = null; post({ type: 'light_hint', value: null }); }
          envReset();
        }
      } catch (e) { /* skip frame */ }
    }

    if (hasFace) {
      updateMesh(W, H);
      if (TUNING.lipInnerMeasure && (makeup.lip || makeup.lipCare)) {
        try { measureLipInner(W, H, now); } catch (e) { /* inner line measurement is best-effort */ }
      }
      if (now - lastLightAt > TUNING.lightEveryMs) {
        // The light estimate (22-35 ms on the phone, 11-08 HUD) only changes when the scene does: a still face in a still
        // scene re-reads it every lightStillMs instead. The lip measurements below keep their own pace (the mouth moves
        // while the face is still).
        const settling = camSettling(now);
        const still = faceSpeed < TUNING.faceStillSpeed && sceneChange < TUNING.sceneStillDiff;
        const sceneDue = settling || now - lastSceneAt >= (still ? TUNING.lightStillMs : 0);
        if (sceneDue && lookMode && faceThisFrame && deferLookSceneForSkin(now, settling)) {
          lookSceneDeferred = true;
        } else {
          lookSceneDeferred = false;
          lastLightAt = now;
          if (sceneDue) {
            lastSceneAt = now;
            try { sampleScene(now, W, H); } catch (e) { /* light estimation is best-effort */ }
          }
          try { envEvaluate(now, W, H); } catch (e) { /* environment guidance is best-effort */ }
          maybeLockWhiteBalance();
          measureLipThickness(W, H);
          try { measureLipEdge(W, H); } catch (e) { /* edge measurement is best-effort */ }
          updateHud();
        }
      }
    }
    if (wantSkinMask()) {
      const skinDue = now - lastFoundSegAt > skinSegGap();
      try { runSegmenter(now, false, skinDue); } catch (e) { /* skin mask is best-effort */ }
    } else { foundSkinReady = false; occGate.lip = occGate.eye = occGate.cheek = 1; }

    fpsFrames++;
    if (now - fpsAt >= 1000) { fps = fpsFrames; fpsFrames = 0; fpsAt = now; segPerSec = segCount; segCount = 0; segLightPerSec = segLightN; segLightN = 0; }

    try {
      const frameRendered = renderer.render(W, H, pendingRender && pendingRenderZone, !!pendingRestore);
      if ((pendingRender || pendingRestore) && faceThisFrame && frameRendered && !renderer.lost) {
        post(Object.assign({ type: pendingRestore ? 'restore_result' : 'render_result', status: 'rendered' }, pendingRestore || pendingRender));
        pendingRender = null; pendingRestore = null;
      }
    } catch (e) {
      // Was silent: an exception here means nothing is drawn this frame. Keep the message for the HUD (and the console, once).
      renderErrors++;
      if (renderErrLast !== String(e && e.message)) { renderErrLast = String(e && e.message); console.error('AR render: ' + renderErrLast); }
      if (pendingRender || pendingRestore) {
        post(Object.assign({ type: pendingRestore ? 'restore_result' : 'render_result', status: 'failed' }, pendingRestore || pendingRender));
        pendingRender = null; pendingRestore = null;
      }
    }
    if (hudOn || guide) drawOverlay(W, H);
  }
  // 11-19 (plan step 2-a): HUD measures only, nothing reads them. frame = processFrame start to end; lat = camera frame time
  // (requestVideoFrameCallback captureTime, else presentationTime; none on the rAF path) to the end of processFrame (the
  // compositor's display delay is not in it); jit = per-frame movement of the drawn (filtered) nose tip while the face is
  // still. Last 120 frames, p50 / p95.
  const PERF_N = 120;
  const perf = { frame: new Float32Array(PERF_N), lat: new Float32Array(PERF_N), jit: new Float32Array(PERF_N), nFrame: 0, nLat: 0, nJit: 0, latSrc: '-', px: NaN, py: NaN };
  function perfPush(key, v) {
    const n = 'n' + key[0].toUpperCase() + key.slice(1);
    perf[key][perf[n] % PERF_N] = v; perf[n]++;
  }
  function perfPct(key, q) {
    const m = Math.min(perf['n' + key[0].toUpperCase() + key.slice(1)], PERF_N);
    if (!m) return NaN;
    const a = Array.from(perf[key].subarray(0, m)).sort((x, y) => x - y);
    return a[Math.min(m - 1, Math.round(q * (m - 1)))];
  }
  function perfFrame(t0, camT, src) {
    const t1 = performance.now();
    perfPush('frame', t1 - t0);
    if (camT > 0 && t1 - camT >= 0 && t1 - camT < 2000) { perfPush('lat', t1 - camT); perf.latSrc = src; }
    if (!hasFace) { perf.px = NaN; return; }
    const W = video.videoWidth, H = video.videoHeight;
    const x = sx[1] * W, y = sy[1] * H;
    if (faceSpeed < TUNING.faceStillSpeed && perf.px === perf.px) perfPush('jit', Math.hypot(x - perf.px, y - perf.py));
    perf.px = x; perf.py = y;
  }
  function perfHud() {
    const p = (key) => { const a = perfPct(key, 0.5), b = perfPct(key, 0.95); return a === a ? a.toFixed(1) + ' / ' + b.toFixed(1) : '-'; };
    return 'perf frame ' + p('frame') + 'ms  lat(' + perf.latSrc + ') ' + p('lat') + 'ms  jit still ' + p('jit') + 'px n ' + Math.min(perf.nJit, PERF_N);
  }
  // 4-a (11-20, measure only): the values the low-light decisions read, short enough to fit a phone-wide HUD (the long
  // env / cam lines run off the screen). fr = frame brightness (linear mean), face = skin brightness, gr / gN = grain and
  // grain x sqrt(skin), then the dark flag. exp = the camera's current exposure time / ISO / mode (raw units, '-' when the
  // WebView does not report them), hold = the white-balance-lock settle window (3-a), wb = lock result.
  function lowHud() {
    const n = (v, d) => (Number.isFinite(v) ? v.toFixed(d) : '-');
    return 'low fr ' + n(envM.frameLum, 3) + ' face ' + n(envM.faceLum, 3) + ' gr ' + n(light.grain, 3) + ' gN ' + n(light.grain * Math.sqrt(Math.max(1e-4, light.skinMeanLum)), 4) + (envState.on.dark ? ' DARK' : ' -');
  }
  function expHud() {
    let set = {};
    try { set = camTrack && camTrack.getSettings ? camTrack.getSettings() || {} : {}; } catch (e) { /* not offered */ }
    const v = (x) => (x == null ? '-' : typeof x === 'number' ? String(+x.toFixed(1)) : String(x));
    return 'exp t ' + v(set.exposureTime) + ' iso ' + v(set.iso) + ' ' + v(set.exposureMode) + '  hold ' + (camSettling(performance.now()) ? 'on' : '-') + '  wb ' + wbInfo.result;
  }
  // Camera controls this WebView offers: constraint supported (Y/N), capability range or modes, current setting (=). Read
  // only while the HUD is on; 'apply' is the white-balance lock attempt (tryLockWhiteBalance). No control is requested here.
  let camTrack = null;
  const CAM_KEYS = [['whiteBalanceMode', 'wb'], ['colorTemperature', 'ct'], ['exposureMode', 'expM'], ['exposureTime', 'expT'], ['exposureCompensation', 'expC'], ['iso', 'iso']];
  function camHud() {
    if (!camTrack) return 'cam -';
    let sup = {}, caps = {}, set = {};
    try { sup = navigator.mediaDevices.getSupportedConstraints ? navigator.mediaDevices.getSupportedConstraints() || {} : {}; } catch (e) { /* not offered */ }
    try { caps = camTrack.getCapabilities ? camTrack.getCapabilities() || {} : {}; } catch (e) { /* not offered */ }
    try { set = camTrack.getSettings ? camTrack.getSettings() || {} : {}; } catch (e) { /* not offered */ }
    const cap = (c) => c == null ? '-' : Array.isArray(c) ? (c.join('/') || '-') : typeof c === 'object' ? c.min + '..' + c.max : String(c);
    return 'cam ' + CAM_KEYS.map(([k, s]) => s + ' ' + (sup[k] ? 'Y' : 'N') + ' ' + cap(caps[k]) + ' =' + (set[k] == null ? '-' : set[k])).join(' | ') + '  apply ' + wbInfo.result;
  }
  // Prefer requestVideoFrameCallback (fires once per camera frame, AR_SPEC 6-1); else poll with rAF.
  function onVideoFrame(t, meta) {
    video.requestVideoFrameCallback(onVideoFrame);
    if (faceWorker.ready) {
      // The worker's results drive processFrame; a camera frame only marks that a new image is there to send.
      faceWorker.fresh = true;
      faceWorker.capT = meta ? meta.captureTime || meta.presentationTime || 0 : 0;
      // A result that never came back (worker hiccup) must not stop the camera: give up on it after a second.
      if (faceWorker.busy && performance.now() - faceWorker.sentAt > 1000) { faceWorker.busy = false; faceWorker.errors++; }
      kickFaceWorker();
      return;
    }
    const t0 = performance.now();
    processFrame(t0);
    perfFrame(t0, meta ? meta.captureTime || meta.presentationTime || 0 : 0, meta && meta.captureTime ? 'cap' : 'pres');
  }
  function onAnimationFrame(now) {
    requestAnimationFrame(onAnimationFrame);
    if (video.currentTime === lastVideoTime) return;
    lastVideoTime = video.currentTime;
    const t0 = performance.now();
    processFrame(now);
    perfFrame(t0, 0, '-');
  }
  function startLoop() {
    if (typeof video.requestVideoFrameCallback === 'function') video.requestVideoFrameCallback(onVideoFrame);
    else requestAnimationFrame(onAnimationFrame);
  }

  async function matchTrackToScreen(track) {
    if (!track || !track.applyConstraints) return;
    try {
      await track.applyConstraints({ height: { ideal: 720, max: 960 } });
    } catch (e) { /* keep the opened mode */ }
  }
  async function openFrontCamera() {
    const tries = [
      { facingMode: 'user', height: { ideal: 720, max: 960 } },
      { facingMode: 'user' },
    ];
    let lastErr = null;
    for (let i = 0; i < tries.length; i++) {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ video: tries[i], audio: false });
        const track = stream.getVideoTracks()[0];
        await matchTrackToScreen(track);
        return stream;
      } catch (e) {
        lastErr = e;
        if (e && (e.name === 'NotAllowedError' || e.name === 'SecurityError')) throw e;
      }
    }
    throw lastErr || new Error('getUserMedia failed');
  }

  async function createLandmarker(vision, files, delegate) {
    return vision.FaceLandmarker.createFromOptions(files, {
      baseOptions: { modelAssetPath: MODEL_URL, delegate },
      runningMode: 'VIDEO',
      numFaces: 1,
      // 11-08: blendshapes give the eye closure directly (eyeBlinkLeft/Right) instead of a lid-gap guess from landmarks.
      outputFaceBlendshapes: true,
      minFaceDetectionConfidence: 0.5,
      minTrackingConfidence: 0.5,
    });
  }
  async function createSegmenter(vision, files, delegate) {
    return vision.ImageSegmenter.createFromOptions(files, {
      baseOptions: { modelAssetPath: SEG_MODEL_URL, delegate },
      runningMode: 'VIDEO',
      outputCategoryMask: true,
      outputConfidenceMasks: true, // class 3 (face skin) probability for the foundation mask: soft bangs edge instead of a hard 0/1 cut
    });
  }

  // Camera info (6-6-1 ③): read color temperature, lock white balance after auto WB settles. Optional.
  // One attempt per camera start, once the camera's auto white balance has settled on this room: a face is
  // tracked (this runs from the face branch) and the last background color estimate barely moved.
  function maybeLockWhiteBalance() {
    if (!wbTrack) return;
    const age = performance.now() - wbStartAt;
    if (age < TUNING.wbLockMinMs) return;
    const settled = light.colorSamples >= 2 && light.colorDelta < TUNING.wbStableDelta;
    if (!settled && age < TUNING.wbLockMaxMs) return;
    const track = wbTrack;
    wbTrack = null;
    tryLockWhiteBalance(track);
  }
  // 11-19: what this camera allows (HUD 'wb' line), so a phone capture tells whether the white balance was really
  // locked; without 'manual' the colour comes from the screen analysis only (never reported as a camera setting).
  const wbInfo = { result: 'pending', modes: '', ct: '', exp: '', expTime: 0, iso: 0 };
  function tryLockWhiteBalance(track) {
    try {
      const caps = track.getCapabilities ? track.getCapabilities() : null;
      if (!caps) { wbInfo.result = 'no-caps'; return; }
      const settings = track.getSettings ? track.getSettings() : {};
      if (settings.colorTemperature) colorTempK = settings.colorTemperature;
      wbInfo.modes = (caps.whiteBalanceMode || []).join('/');
      wbInfo.ct = caps.colorTemperature ? caps.colorTemperature.min + '-' + caps.colorTemperature.max : '';
      wbInfo.exp = (caps.exposureMode || []).join('/');
      // 11-19: exposure the camera reports, where it does (display only; support differs per device).
      if (settings.exposureTime) wbInfo.expTime = settings.exposureTime;
      if (settings.iso) wbInfo.iso = settings.iso;
      wbInfo.result = 'unsupported';
      if (caps.whiteBalanceMode && caps.whiteBalanceMode.indexOf('manual') >= 0) {
        wbInfo.result = 'trying';
        // Pass the current temperature along: 'manual' alone can jump to a default temperature on some phones
        // instead of freezing the one the camera settled on.
        const wb = { whiteBalanceMode: 'manual' };
        const ct = caps.colorTemperature;
        if (colorTempK && (!ct || (colorTempK >= ct.min && colorTempK <= ct.max))) wb.colorTemperature = colorTempK;
        track.applyConstraints({ advanced: [wb] })
          .then(() => { wbLocked = true; wbInfo.result = 'locked'; envCameraChanged(performance.now()); })
          .catch(() => { wbInfo.result = 'rejected'; });
      }
    } catch (e) { wbInfo.result = 'error'; }
  }

  async function start() {
    setStatus('loading');
    post({ type: 'hello' });
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      setStatus('unavailable', 'getUserMedia not supported');
      return;
    }
    let stream;
    try {
      stream = await openFrontCamera();
      video.srcObject = stream;
      await video.play();
    } catch (e) {
      const name = e && e.name;
      setStatus(name === 'NotAllowedError' || name === 'SecurityError' ? 'denied' : 'unavailable', String(e && e.message));
      return;
    }
    const track = stream.getVideoTracks()[0];
    wbLocked = false;
    wbTrack = track || null;
    camTrack = track || null;
    wbStartAt = performance.now();

    try {
      masks = paintMasks();
      // The default shading is built in idle slices, so choosing a shading colour finds it ready (else it is built on the spot).
      masks.startDefault();
      renderer = createGLRenderer();
    } catch (e) {
      renderer = null;
    }
    if (!renderer) {
      setStatus('unavailable', 'webgl unavailable');
      return;
    }
    startLoop();

    let vision, files;
    const bundleUrl = 'https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@' + VERSION + '/vision_bundle.mjs';
    const wasmUrl = 'https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@' + VERSION + '/wasm';
    try {
      vision = await import(bundleUrl);
      files = await vision.FilesetResolver.forVisionTasks(wasmUrl);
      // 12-02 (PERF-AR-01): the face worker first; main-thread detection if it does not start.
      if (faceWorkerSupported()) {
        try { const wl = await startFaceWorker(bundleUrl, wasmUrl); if (wl) { landmarker = wl; landmarkerDelegate = 'gpu-worker'; } } catch (e) { stopFaceWorker(); }
      }
      if (!landmarker) {
        const faceFirst = TUNING.faceDelegate === 'CPU' ? 'CPU' : 'GPU', faceSecond = faceFirst === 'CPU' ? 'GPU' : 'CPU';
        try { landmarker = await createLandmarker(vision, files, faceFirst); landmarkerDelegate = faceFirst.toLowerCase(); }
        catch (e) { landmarker = await createLandmarker(vision, files, faceSecond); landmarkerDelegate = faceSecond.toLowerCase(); }
      }
    } catch (e) {
      setStatus('unavailable', 'model: ' + String(e && e.message));
      return;
    }
    // Segmenter feeds light color and the foundation face-skin mask; AR keeps running without it.
    // 12-02 (PERF-AR-01): in its own worker when the face worker runs; on the page otherwise.
    if (faceWorker.ready && TUNING.segWorker) {
      try { segmenter = await startSegWorker(bundleUrl, wasmUrl); if (segmenter) segDelegateUsed = String(TUNING.segWorkerDelegate).toLowerCase() + '-worker'; } catch (e) { stopSegWorker(); segmenter = null; }
    }
    if (!segmenter) {
      const segFirst = TUNING.segDelegate === 'CPU' ? 'CPU' : 'GPU', segSecond = segFirst === 'CPU' ? 'GPU' : 'CPU';
      try { segmenter = await createSegmenter(vision, files, segFirst); segDelegateUsed = segFirst.toLowerCase(); }
      catch (e) {
        try { segmenter = await createSegmenter(vision, files, segSecond); segDelegateUsed = segSecond.toLowerCase(); } catch (e2) { segmenter = null; }
      }
    }
  }

  document.addEventListener('visibilitychange', () => {
    const stream = video.srcObject;
    if (!stream) return;
    stream.getVideoTracks().forEach((t) => { t.enabled = !document.hidden; });
  });
  // Release the models and the camera when the page goes away, so a quick tab switch does not stack two pages' GPU / WASM memory.
  window.addEventListener('pagehide', () => {
    try { if (landmarker) landmarker.close(); } catch (e) { /* closing is best-effort */ }
    try { if (segmenter) segmenter.close(); } catch (e) { /* closing is best-effort */ }
    landmarker = null;
    segmenter = null;
    try {
      const stream = video.srcObject;
      if (stream) stream.getTracks().forEach((t) => t.stop());
    } catch (e) { /* the stream may already be gone */ }
  });

  start();
</script>
</body>
</html>`;
