import type { ApplicationProfileOverrides, MakeupZone, Texture, ZoneGeometry } from '@/types';

/**
 * Render-only finish of a video look, applied in the look AR only (lib/videoLookMakeup.ts): the painted colour, shape and
 * look-mode effects (soft-light blush, skin grade, glow). The product, its shade and the cart are never changed.
 * User decision (2026-11-13): in the video look AR, reproducing the video's finished face comes before the product-AR
 * principles (AR_SPEC 1-1 to 1-3, 6-5-3). Values are tuned against the video's finished frame (by eye, and where a
 * bare photo of the same face exists, by zone ΔE against the finished photo).
 */
export type VideoLookZoneStyle = {
  hex?: string;
  hexTo?: string;
  texture?: Texture;
  geometry?: ZoneGeometry;
  overrides?: ApplicationProfileOverrides;
};

// 12-01 (user: in the look AR the lip colour stayed above the upper lip line; the product AR starts the upper lip at 0.1 and
// settles onto the lip line). The looks' overlip / peakOverdraw were a fixed outward band on top of that settle, so the
// look lips now carry none and settle onto the lip line like the product. An overlip the user asks for (chat) still applies.
export const VIDEO_LOOK_STYLES: Readonly<Record<string, Partial<Record<MakeupZone, VideoLookZoneStyle>>>> = {
  // 카리나 멧갈라: cool-pink even skin, a wide pink flush from the cheeks to the nose tip, short upturned dark wing with a
  // brown lower lash line, defined lashes, champagne lid → brown outer V, ash-straight brows, milky-pink glass lips
  // (first fit: user bare/final pair 2026-11-17; refit: video captures 2026-12-01, below). Product hex and cart stay untouched.
  n5otfjJSSQc: {
    // Video capture fit (2026-12-01, AR_SPEC 1-13 video look exception; research/look6/pair_fit.py, bare 9.5 s / final 254 s,
    // r5 nf07_c14): face ΔE 7.16→6.45, cheek 6.57→4.65, nose tip 6.24→3.61, forehead 5.48→3.92, chin 7.01→4.89. The 11-17
    // skin tint and the warm product foundation turned the skin yellow (forehead b* +5 vs the video); the video skin is cool
    // pink. The blush is a wide soft flush that reaches the nose tip, the lower lash line is a brown smudge with clear lashes,
    // and the lip is a little lighter and warmer than before (lip core ΔL -4.2→-2.5 vs the video). No lenses / face warp.
    foundation: {
      overrides: {
        coverageMultiplier: 0.2,
        skinEven: 1,
        skinWide: 0.45,
        lightAdapt: 0.7,
        toneMap: 0.55,
        skin: { tint: '#F4D0DC', tone: 0.42, clean: 0.45 },
      },
    },
    blush: {
      hex: '#E8789A',
      geometry: { blushPlacement: 'apple', blushSize: 1.9, blushSoftness: 1 },
      overrides: {
        coverageMultiplier: 1.4, softLight: 3.3, blushColor: 1.1, skinAdapt: 0.45, skinWarmth: 0, lightAdapt: 0.7, noseFlush: 0.7,
      },
    },
    highlighter: {
      hex: '#F0E0D4',
      geometry: { areas: ['nose_bridge', 'under_eye', 'chin', 'philtrum'] },
      overrides: { coverageMultiplier: 0.85 },
    },
    contour: { hex: '#C4A090', overrides: { coverageMultiplier: 0.35 } },
    eyeshadow: {
      hex: '#F5D8D6',
      hexTo: '#A2837A',
      geometry: { innerPoint: { hex: '#FBECEA', a1: 0.14, radius: 0.055 } },
      overrides: { coverageMultiplier: 0.32, underEyePearl: 0.3 },
    },
    eyeliner: {
      hex: '#4A3430',
      geometry: { length: 0.14, thickness: 0.05, angle: 8, linerSoftness: 0.45, linerLower: true, linerLowerThickness: 0.045 },
      overrides: { coverageMultiplier: 0.6, linerTaper: 1 },
    },
    mascara: {
      hex: '#2A201C',
      geometry: {
        length: 1.7, lashCount: 20, lashSweep: 0.22, lashClump: 0.12, lashFan: 42, lashJitter: 0.85, lashWidth: 0.6,
        lowerCount: 8, lowerLen: 1.8, lowerAlpha: 2.6,
      },
      overrides: { coverageMultiplier: 1, lashCurl: 1 },
    },
    brow: { hex: '#8B7358', overrides: { coverageMultiplier: 0.75 } },
    lip: {
      // Expo Go 11-17: a light pigment layer lifted the lip above the wearer's own (grey-lilac, floating), so the pigment stays
      // thin. 12-01: the video lip is warmer and lighter than #B87884 rendered (a* -2.3, b* -3.1); the final lip core sits
      // +2.1 L over the bare lip, this renders -0.4 (before -2.1).
      // 12-01 Expo Go (user: purple on a darker lip): the full hue swap (lipColor 1) put a cool pink at the dark lip's low
      // luminance, which reads mauve. Hue swap 0.85, a little more warm pigment (skinAdapt 0.25) and lipDarkLift on dark lips.
      // Headless lip-vs-cheek Lab gap to the video lip: normal bare lip 2.19 -> 1.74 (hue 17 -> 20 deg, video 20), darkened
      // bare lip 8.12 -> 3.06 (lip - cheek L -21.5 -> -16.8, video -13.8).
      hex: '#C8868E',
      geometry: { centerHighlight: 0.22 },
      overrides: {
        coverageMultiplier: 0.35, lipColor: 0.85, lipGradient: 0.5, lipGloss: 1.5, skinAdapt: 0.25, skinWarmth: 0, lightAdapt: 0.7,
        lipDarkLift: 1,
        material: { roughness: 0.04, specular: 2.0 },
      },
    },
  },
  // 딸기 토끼상: warm even skin, a wide rose flush on the cheeks, a soft brown-pink lid, sparse brown lash clumps and a
  // blurred coral-red velvet lip (bare/final pair fit 2026-11-17, research/data/look6/ZAozXs-ZZik/pair s8: face ΔE 10.71→8.06;
  // the catalog look covered the face white, drew spiky false lashes and a lavender lip). No lenses.
  'ZAozXs-ZZik': {
    foundation: {
      overrides: { coverageMultiplier: 0.25, skinEven: 1, skinWide: 0.45, skin: { tint: '#F2C8BE', tone: 0.15, clean: 0.4 } },
    },
    blush: {
      hex: '#E2687A',
      geometry: { blushPlacement: 'apple', blushSize: 1.5, blushSoftness: 1 },
      overrides: { coverageMultiplier: 1.25, softLight: 3.3, blushColor: 1.3, skinAdapt: 0.3, skinWarmth: 0 },
    },
    highlighter: { hex: '#F2DCD0', geometry: { areas: ['nose_bridge', 'chin'] }, overrides: { coverageMultiplier: 0.6 } },
    // The olive catalog contour read grey-green on this pink skin.
    contour: { hex: '#B48C80', overrides: { coverageMultiplier: 0.15 } },
    eyeshadow: {
      hex: '#E3A09A', hexTo: '#94605A',
      geometry: { shadowFinish: 'satin', glitter: false, sparkle: 0 },
      overrides: { coverageMultiplier: 0.6, underEyePearl: 0 },
    },
    eyeliner: {
      hex: '#4A3028',
      geometry: { linerSoftness: 0.7 },
      overrides: { coverageMultiplier: 0.25, linerTaper: 0.6 },
    },
    mascara: {
      hex: '#3A2620',
      geometry: {
        falseLash: [], length: 1.35, lashCount: 16, lashSweep: 0.15, lashClump: 0.35, lashFan: 40, lashJitter: 1, lashWidth: 0.5,
        lowerCount: 7, lowerLen: 1.8, lowerAlpha: 2,
      },
      overrides: { coverageMultiplier: 0.45, lashCurl: 1 },
    },
    brow: { hex: '#7C5C4C', overrides: { coverageMultiplier: 0.4 } },
    lip: {
      hex: '#D2504E',
      texture: 'velvet',
      geometry: { centerHighlight: 0.08 },
      overrides: {
        coverageMultiplier: 0.55, lipColor: 0.7, lipGradient: 1, lipGloss: 0.8, skinAdapt: 0.2, skinWarmth: 0,
        material: { roughness: 0.52, specular: 0.48 },
      },
    },
  },
  // 연말 수상템: cool porcelain skin, a cool-pink flush high under the eyes, a pink pearl lid, separated lash clumps and a
  // sheer rose gloss lip (bare/final pair fit 2026-11-17, research/data/look6/4QR0tre9yBI/pair y3b; the catalog look had a peach
  // blush, a flat coral lip and a black wing). The lip hue is pulled from the hex at full chroma, so the hex itself is muted.
  // The bangs cover the brows, so the brow tint stays low (it tinted the bang strands). No lenses.
  '4QR0tre9yBI': {
    foundation: {
      overrides: { coverageMultiplier: 0.35, skinEven: 1, skinWide: 0.45, skin: { tint: '#F4D6DA', tone: 0.25, clean: 0.45 } },
    },
    blush: {
      hex: '#EC8A9E',
      geometry: { blushPlacement: 'under_eye', blushSize: 1.3, blushSoftness: 1 },
      overrides: { coverageMultiplier: 1, softLight: 2.6, blushColor: 1, skinAdapt: 0.3, skinWarmth: 0 },
    },
    highlighter: {
      hex: '#F6ECEC',
      geometry: { areas: ['nose_bridge', 'chin', 'under_eye'] },
      overrides: { coverageMultiplier: 0.7 },
    },
    contour: { hex: '#C9A6A0', overrides: { coverageMultiplier: 0.2 } },
    eyeshadow: {
      hex: '#F0B8BC',
      hexTo: '#C07880',
      geometry: { shadowFinish: 'satin', glitter: false, sparkle: 0, innerPoint: { hex: '#FBEFF0', a1: 0.16, radius: 0.06 } },
      overrides: { coverageMultiplier: 0.6, underEyePearl: 0.35 },
    },
    eyeliner: {
      hex: '#5A3A36',
      geometry: { linerStyle: 'classic_winged', length: 0.05, thickness: 0.04, linerSoftness: 0.6 },
      overrides: { coverageMultiplier: 0.3, linerTaper: 0.8 },
    },
    mascara: {
      hex: '#2A201C',
      geometry: {
        length: 1.45, lashCount: 18, lashSweep: 0.15, lashClump: 0.4, lashFan: 40, lashJitter: 0.9, lashWidth: 0.55,
        lowerCount: 8, lowerLen: 2, lowerAlpha: 2.4,
      },
      overrides: { coverageMultiplier: 0.55, lashCurl: 1 },
    },
    brow: { hex: '#6E5850', overrides: { coverageMultiplier: 0.2 } },
    lip: {
      hex: '#B85A6C',
      texture: 'glossy',
      geometry: { centerHighlight: 0.3 },
      overrides: {
        coverageMultiplier: 0.45, lipColor: 0.4, lipGradient: 1, lipGloss: 1.8, skinAdapt: 0.1, skinWarmth: 0,
        material: { roughness: 0.14, specular: 1.4 },
      },
    },
  },
  // This starting profile follows the peach video's catalog shades and mapped products.
  kWI7_DkDjZ0: {
    foundation: { overrides: { coverageMultiplier: 0.3, skinEven: 0.55 } },
    blush: {
      geometry: { blushPlacement: 'apple', blushSize: 1.25, blushSoftness: 1 },
      overrides: { coverageMultiplier: 0.9, softLight: 2.2, blushColor: 1.05, skinAdapt: 0.35 },
    },
    highlighter: {
      geometry: { areas: ['nose_bridge', 'under_eye'] },
      overrides: { coverageMultiplier: 0.55 },
    },
    eyeshadow: {
      geometry: { shadowFinish: 'satin', glitter: false, sparkle: 0, innerPoint: { hex: '#FCD3CC', a1: 0.13, radius: 0.05 } },
      overrides: { coverageMultiplier: 0.5, underEyePearl: 0.28 },
    },
    mascara: {
      geometry: { falseLash: [] },
      overrides: { coverageMultiplier: 0.6, lashCurl: 0.65 },
    },
    brow: { overrides: { coverageMultiplier: 0.55 } },
    lip: {
      texture: 'glossy',
      geometry: { centerHighlight: 0.12 },
      overrides: {
        coverageMultiplier: 0.45, lipColor: 0.4, lipGradient: 0.75, lipGloss: 1.45,
        material: { roughness: 0.18, specular: 1.2 },
      },
    },
  },
  // 윈터 또렷 청초: cool porcelain skin, a wide cool-pink apple flush, a peach-pink lid with under-eye pearl (no glitter),
  // a thin dark-brown wing, fine dense curled lashes, light-brown brows and a rose gloss gradient lip (user bare/final pair
  // 2026-11-17, research/data/look6/fDqBPI1SaWY/pair w4b: face ΔE 8.97→5.96, bare→final itself 4.94). The catalog look was a
  // yellow-bright foundation, peach matte lip and grey shimmer shadow with glitter. No lenses / face warp.
  fDqBPI1SaWY: {
    foundation: {
      overrides: { coverageMultiplier: 0.25, skinEven: 1, skinWide: 0.45, skin: { tint: '#F0D0D6', tone: 0.18, clean: 0.45 } },
    },
    blush: {
      hex: '#E87090',
      geometry: { blushPlacement: 'apple', blushSize: 1.45, blushSoftness: 1 },
      overrides: { coverageMultiplier: 1.2, softLight: 3.4, blushColor: 1.4, skinAdapt: 0.3, skinWarmth: 0 },
    },
    highlighter: {
      hex: '#F4E8E6',
      geometry: { areas: ['nose_bridge', 'chin', 'under_eye', 'philtrum'] },
      overrides: { coverageMultiplier: 0.95 },
    },
    contour: { hex: '#A89898', overrides: { coverageMultiplier: 0.15 } },
    eyeshadow: {
      hex: '#E8A8B0',
      hexTo: '#B87880',
      geometry: { shadowFinish: 'satin', innerPoint: { hex: '#FBECEC', a1: 0.14, radius: 0.05 }, glitter: false, sparkle: 0 },
      overrides: { coverageMultiplier: 0.45, underEyePearl: 0.45 },
    },
    eyeliner: {
      hex: '#3A2A26',
      geometry: { linerStyle: 'classic_winged', thickness: 0.05, length: 0.1, angle: 10, linerSoftness: 0.4 },
      overrides: { coverageMultiplier: 0.4, linerTaper: 0.9 },
    },
    mascara: {
      hex: '#1E1816',
      geometry: {
        length: 1.55, lashCount: 22, lashSweep: 0.12, lashClump: 0.35, lashFan: 38, lashJitter: 0.9, lashWidth: 0.5,
        lowerCount: 8, lowerLen: 2, lowerAlpha: 2.2,
      },
      overrides: { coverageMultiplier: 0.5, lashCurl: 1 },
    },
    brow: { hex: '#A88878', overrides: { coverageMultiplier: 0.55 } },
    lip: {
      hex: '#A8586A',
      texture: 'glossy',
      geometry: { centerHighlight: 0.22 },
      overrides: {
        coverageMultiplier: 0.45, lipColor: 0.9, lipGradient: 1, lipGloss: 1.65, skinAdapt: 0.1, skinWarmth: 0,
        material: { roughness: 0.16, specular: 1.3 },
      },
    },
  },
  // 설윤 뿌까: rose lips with a soft reflection, muted pink cheeks and a thin brown wing.
  e1gSkUdG6Bo: {
    // Video capture fit (2026-12-01, AR_SPEC 1-13 video look exception; research/look6/pair_fit.py on the creator's bare
    // frame 202.5 s against all four finished close-ups of the intro, 11 s and 12 s left / right; bangs cover the forehead
    // and brows there, so those zones are left out). Core ΔE (lip, cheek, under eye, nose, chin) 5.04→4.50, lid 9.97→9.32.
    // The 11-30 look was redder and brighter than the video: a hot-pink cheek patch (a* +3.4), pink under the eyes (+4.4),
    // a redder lip (+2.3) and a pale lid; the video's dark winged liner barely showed. Lenses are not drawn.
    // The cool base stays sheer so the wearer's shadows and skin texture carry through.
    foundation: { hex: '#C5ADB4', overrides: { coverageMultiplier: 0.2, skinEven: 1, skinWide: 0, lightAdapt: 0.7, toneMap: 0.55, skin: { tint: '#E2CACB', tone: 0.2, clean: 0.3 } } },
    blush: {
      hex: '#C3597D',
      geometry: { blushPlacement: 'side', blushSize: 1.3, blushSoftness: 1 },
      overrides: { coverageMultiplier: 0.6, softLight: 1.8, blushColor: 0.8, skinAdapt: 0.6, skinWarmth: 0.28, lightAdapt: 0.7 },
    },
    highlighter: {
      hex: '#E3C6CA',
      geometry: { areas: ['nose_bridge', 'chin', 'under_eye'] },
      overrides: { coverageMultiplier: 0.4 },
    },
    contour: { hex: '#AE9598', overrides: { coverageMultiplier: 0.45 } },
    eyeshadow: {
      hex: '#D09C98',
      hexTo: '#8E6A66',
      geometry: { innerPoint: { hex: '#FBE8ED', a1: 0.1, radius: 0.06 } },
      overrides: { coverageMultiplier: 0.65, underEyePearl: 0.3 },
    },
    // 11-17 device: length 0.5 + hard edge read as a floating upward triangle on other faces. Keep a short soft
    // extension of the lash line. 12-01: the intro close-ups show a dark, defined wing, so it is darker and a little thicker
    // and longer (still well short of 0.5).
    eyeliner: { hex: '#2E2220', geometry: { length: 0.32, thickness: 0.07, angle: -5, linerSoftness: 0.42 }, overrides: { coverageMultiplier: 0.9, linerTaper: 1 } },
    mascara: {
      hex: '#3B2A24',
      geometry: { length: 1.45, lashCount: 18, lashSweep: 0.35, lashClump: 0.28, lashFan: 45, lashJitter: 0.8, lashWidth: 0.5, lowerCount: 6, lowerLen: 1.4 },
      overrides: { coverageMultiplier: 0.8, lashCurl: 1 },
    },
    brow: { overrides: { coverageMultiplier: 0.45 } },
    lip: {
      hex: '#B46068',
      geometry: { centerHighlight: 0.14 },
      overrides: {
        coverageMultiplier: 0.42, lipColor: 0.55, lipGradient: 0.65, lipGloss: 1.45, skinAdapt: 0.45, skinWarmth: 0.16, lightAdapt: 0.7,
        material: { roughness: 0.14, specular: 1.35 },
      },
    },
  },
};

export function hasVideoLookStyle(videoId: string): boolean {
  return Object.prototype.hasOwnProperty.call(VIDEO_LOOK_STYLES, videoId);
}

export function videoLookStyle(videoId: string, zone: MakeupZone): VideoLookZoneStyle | undefined {
  const look = Object.prototype.hasOwnProperty.call(VIDEO_LOOK_STYLES, videoId) ? VIDEO_LOOK_STYLES[videoId] : undefined;
  return look && Object.prototype.hasOwnProperty.call(look, zone) ? look[zone] : undefined;
}
