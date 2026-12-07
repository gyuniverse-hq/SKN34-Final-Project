/** Domain types shared by the app (client) and API routes (server). */

export type ProductCategory = 'lip' | 'cheek' | 'eye' | 'base' | 'skincare' | 'suncare' | 'tool';

export type MakeupZone = 'lip' | 'blush' | 'eyeshadow' | 'eyeliner' | 'mascara' | 'highlighter' | 'contour' | 'brow' | 'foundation';

export type Texture = 'matte' | 'velvet' | 'glossy' | 'satin' | 'sheer' | 'cream' | 'shimmer';
/** Lid paint chips only. Catalog Texture stays the 7 product names. */
export type ShadowFinish = 'matte' | 'satin' | 'shimmer' | 'metallic' | 'glitter' | 'glossy';
/** Glitter traits read from the product name: metallic glitter, sequin-size flakes, strong iridescence. */
export interface ShadowParticle {
  metal: boolean;
  large: boolean;
  holo: boolean;
}
/** How a shade color was obtained (AR_SPEC 1-8). Measured values always win over estimates. */
export type MeasureMethod = 'measured' | 'user_verified' | 'estimated' | 'placeholder';

/** CIE Lab, D65. */
export interface LabColor {
  L: number;
  a: number;
  b: number;
}

/** Cosmetic care filters for `GET /api/products?concerns=`. Never a medical diagnosis. */
export type SkinConcern =
  | 'dryness'
  | 'oiliness'
  | 'sensitivity'
  | 'blemish'
  | 'pores'
  | 'pigmentation'
  | 'wrinkles';

export interface ProductQuery {
  q?: string;
  category?: ProductCategory;
  concerns?: SkinConcern[];
}

export interface ProductDiscoveryOrder {
  hot: string[];
  makeup: string[];
  skincare: string[];
  newArrivals: string[];
}

/** Concern codes derived on device from analysis + survey and confirmed by the user. */
export interface SkinRecommendationRequest {
  concerns: SkinConcern[];
  limit: number;
}

export interface SkinRecommendationMatch {
  product: Product;
  matchedConcerns: SkinConcern[];
  /** Number of matching concerns; not a probability or an efficacy score. */
  score: number;
}

export interface SkinRecommendationResponse {
  strategyVersion: 'skin-concern-v1';
  concerns: SkinConcern[];
  status: 'ok' | 'no_concerns' | 'empty_catalog' | 'no_matches';
  matches: SkinRecommendationMatch[];
}

export interface Shade {
  id: string;
  name: string;
  hex: string;
  measureMethod?: MeasureMethod;
  /** Where an estimated color came from (AR_SPEC 6-15-2). */
  colorSource?: 'measured' | 'option_chip' | 'color_compare' | 'product_photo' | 'official_hex' | 'placeholder';
  colorFamily?: 'red' | 'coral' | 'pink' | 'berry' | 'nude' | 'brown';
  labEstimated?: LabColor;
  /** 0..1 confidence of the color extraction, when the source reports one. */
  colorConfidence?: number;
  colorCheckedAt?: string;
  /** Optional research-derived application characteristics for this exact shade. */
  applicationProfile?: ApplicationProfile;
}

export interface Product {
  id: string;
  brand: string;
  name: string;
  /** Korean product name shown to store staff in the in-store shopping list. */
  nameKo: string;
  category: ProductCategory;
  /** Null for products that can't be tried on (skincare, base). */
  makeupZone: MakeupZone | null;
  /** Unknown for categories where finish is not required. */
  texture: Texture | null;
  /** Reference retail price in KRW. Live prices come from /api/products/:id/offers. */
  priceKRW: number;
  volume: string;
  shades: Shade[];
  description: string;
  keyIngredients: string[];
  tags: string[];
  imageUrl: string;
  /** Query used to look the product up on shopping search providers. */
  searchKeyword: string;
  /** How `texture` was decided (AR_SPEC 6-15-2). */
  textureSource?: 'measured' | 'team_panel' | 'name_keyword' | 'official_description' | 'review_summary' | 'review_survey' | 'default';
  /** Page the product data was checked on, and when (YYYY-MM-DD). */
  sourceUrl?: string;
  checkedAt?: string;
}

export interface LookItem {
  productId: string;
  shadeId?: string;
  step: 'prep' | 'base' | 'eyes' | 'cheeks' | 'lips';
}

/** Highlighter regions: forehead centre, nose T-zone, under-eye triangle, philtrum, chin tip, cheekbone (11-11). */
export type HighlightArea = 'forehead' | 'nose_bridge' | 'under_eye' | 'chin' | 'philtrum' | 'cheekbone';
/**
 * Face type the highlighter layout follows (11-11 user reference chart): the five shapes the page can measure, plus
 * gaunt (볼살이 적은 타입), which only the user can pick. It sets which regions are on and their shape and direction.
 */
export type HighlightFace = 'round' | 'square' | 'oblong' | 'oval' | 'heart' | 'gaunt';
/** Placement templates for the face-fit highlighter and shading (ids only; no template means today's shape). */
export type HighlighterStyle = 'natural_cheek' | 'glass_c_zone' | 'nose_tip' | 'under_eye_smile' | 'cupid_bow' | 'forehead_center';
export type ContourStyle = 'jawline' | 'nose';

/** Where the blush sits: on the cheekbone apple, closer to the eye, or out toward the ear. */
export type BlushPlacement = 'apple' | 'under_eye' | 'side';

/** A small round accent on the lid's inner corner (the "눈앞머리" pearl). */
export interface InnerPoint {
  hex: string;
  /** Coverage 0..1. */
  a1: number;
  /** Radius as a share of the eye width. */
  radius: number;
}

/**
 * Shape of a zone (AR_SPEC 5 RecipeStep.geometry). Unset fields use the app's defaults.
 * Eyeliner: length = wing length and thickness = line thickness at the outer corner, both as a share of
 * the eye width, angle = wing angle above the eye axis in degrees (negative = puppy, below the axis),
 * linerStyle = classic_winged | puppy | tightline (omitted: inferred from angle/length).
 * linerSoftness 0 (crisp) .. 1 (smudged), linerLower = also draw the lower lid line, linerLowerThickness = its
 * thickness as a share of the eye width (default 0.03). All optional; unset keeps the look as it was.
 * Mascara: length = lash length and thickness = lash density, both as a multiple of the default (1);
 * lower = false leaves the lower lashes out.
 * Lip: overlip = outer line pushed out by this share of the mouth width (0..0.06, the Cupid's-bow peaks by
 * peakOverdraw more, 0..0.05; both shrink as the mouth opens), centerHighlight = brightness added at the
 * centre of the lips (0..0.3, color kept).
 * Eyeshadow: innerPoint = pearl accent at the inner corner, pearl = brightness added at the middle of the lid
 * (0..0.5, it moves with the head, color kept), shadowFinish = matte | shimmer | glitter | glossy (lid chips).
 * sparkle 0 still means matte (no particles) for older looks. glitter bool is unused.
 * Blush: blushPlacement, blushSize (multiple of the default size) and blushSoftness (0 hard edge .. 1 very soft)
 * make the cheek ellipse follow the face points instead of the default shape.
 * Highlighter: areas = only these regions (default: the set the face type recommends), hlFace = face type the layout
 * follows (absent = measured on the page, oval until measured), intensity = multiple of its strength.
 * hlStyle / contourStyle = placement template of the highlighter / shading (absent = the standard shape).
 */
export type EyelinerStyle = 'classic_winged' | 'puppy' | 'tightline';

/**
 * One bunch of attached false lashes (look camera only, drawn with the mascara).
 * u: 0 inner corner → 1 outer corner. mm: strand length. spread: root spacing across the bunch (share of the lid).
 * converge: 0 = tips fan out, 1 = tips meet (A-shape). lift: curl strength, 1 = same as the natural mascara lashes.
 */
export interface FalseLashCluster {
  edge: 'upper' | 'lower';
  u: number;
  mm: number;
  strands: number;
  spread: number;
  converge: number;
  lift: number;
}

export interface ZoneGeometry {
  falseLash?: FalseLashCluster[];
  /**
   * Mascara lash shape read from the look video (research/lash_ref/looks.json). All optional; unset = renderer default.
   * lashCount: strands per upper lid (6..40). lashSweep: bend toward the outer corner (0 = straight). lashClump: tip pull
   * toward the 3-strand group (0..0.5). lashFan: spread over the lid in degrees (0 = parallel). lashJitter: 0 evenly
   * spaced and equal length .. 1.5 uneven. lowerLen / lowerAlpha: lower lash length / opacity multiple. lashWidth: strand width multiple.
   */
  lashCount?: number;
  lashSweep?: number;
  lashClump?: number;
  lashFan?: number;
  lashJitter?: number;
  lowerLen?: number;
  lowerAlpha?: number;
  /** Lower lash strands per eye (0..12); unset = a quarter of the upper count, at most 8. */
  lowerCount?: number;
  /** Attached bunch length multiple (falseLash). */
  falseLashLen?: number;
  lashWidth?: number;
  length?: number;
  angle?: number;
  thickness?: number;
  linerStyle?: EyelinerStyle;
  linerSoftness?: number;
  linerLower?: boolean;
  linerLowerThickness?: number;
  upperLine?: boolean;
  underline?: boolean;
  underlineThickness?: number;
  underlineAlpha?: number;
  underlineStart?: number;
  underlineLength?: number;
  underlineJoin?: boolean;
  lower?: boolean;
  overlip?: number;
  peakOverdraw?: number;
  centerHighlight?: number;
  innerPoint?: InnerPoint;
  areas?: HighlightArea[];
  hlFace?: HighlightFace;
  hlStyle?: HighlighterStyle;
  contourStyle?: ContourStyle;
  pearl?: number;
  sparkle?: number;
  glitter?: boolean;
  shadowFinish?: ShadowFinish;
  blushPlacement?: BlushPlacement;
  blushSize?: number;
  blushSoftness?: number;
  intensity?: number;
}

/** Zones that share one color: change a product in one and the others follow (when `followOnChange`). */
export interface ColorLink {
  zones: MakeupZone[];
  hex: string;
  followOnChange: boolean;
}

/** Lip oil / balm family (lib/lipCare.ts): drawn see-through with the shine kept; tint 0..1 = how much of the chip colour may show. */
export interface ZoneCare {
  kind: 'oil' | 'balm';
  tint: number;
}

/** Bounded renderer controls; omitted fields retain the existing texture defaults. */
export interface ApplicationProfileOverrides {
  material?: Partial<
    Record<
      | 'a1'
      | 'translucent'
      | 'detail'
      | 'roughness'
      | 'specular'
      | 'glossScale'
      | 'rimTilt'
      | 'overlay'
      | 'opacity'
      | 'cavity'
      | 'shadeMatch',
      number
    >
  >;
  shadowFinish?: Partial<Record<'opacity' | 'roughness' | 'sparkleDensity' | 'specular', number>>;
  /** Multiplies the existing coverage, preserving the user's intensity control. */
  coverageMultiplier?: number;
  /** Video look only (blush): soft-light blend at this gain on the blush coverage instead of the powder layer. */
  softLight?: number;
  /** Video look only (foundation): skin graded toward `tint` by soft light (`tone` 0..1) and small dark spots evened (`clean` 0..1). */
  skin?: { tint: string; tone: number; clean: number };
  /** Video look only (highlighter): screen-blended glow at this gain on the highlighter coverage. */
  glow?: number;
  /** Video look lip: inner color strength fading at the outer edge, and central lower-lip wet reflection. */
  lipGradient?: number;
  lipGloss?: number;
  /** Video look only: a joined Bezier wing instead of the polygon tail. */
  linerTaper?: number;
  /** Video look only: cubic, individually curled and tapered lash ribbons (0..1). */
  lashCurl?: number;
  /** Video look only: wider, skin-colour-rejected blemish ring, 8 additional camera samples (0..1). */
  skinWide?: number;
  /** Video look only: softly feathered pearl band just below the lower lash line (0..1). */
  underEyePearl?: number;
  /** Video look only (lip): extra coverage multiple when the wearer's bare lip is dark against the skin (0..1, 0 = off). */
  lipDarkLift?: number;
  /** Video look only (blush with a placement): flush on the nose tip in the blush colour (0..1, 0 = off). */
  noseFlush?: number;
  /** Video look only (foundation): frequency-separated tone evening, fine texture kept (0..1). */
  skinEven?: number;
  /** Video look only: colour-blend gain of the blush hue on its coverage (0..8), and of the lip hue on the inner lip (0..1). */
  blushColor?: number;
  lipColor?: number;
  /** Video look only: small pigment correction above a measured skin warmth threshold (both 0..1). */
  skinAdapt?: number;
  skinWarmth?: number;
  /**
   * Video look only: multiply look foundation tint / blush / lip pigment by the estimated scene light colour and
   * exposure (0..1), keeping luminance so coverage feel stays. 0 = product/look colours unchanged.
   */
  lightAdapt?: number;
  /**
   * Video look only (read from foundation): pull liner / mascara / lip layer brightness toward the camera pixel's
   * luminance vs face mean (0..1). Cheap local tone match; 0 = unchanged.
   */
  toneMap?: number;
}

/** Video-fit evidence must include a separate validation comparison. */
export interface ApplicationProfile {
  source: 'video-fit';
  videoId: string;
  fitFrameSeconds: number;
  validationFrameSeconds: number;
  validationView: 'different-angle';
  fitErrorBefore: number;
  fitErrorAfter: number;
  validationErrorBefore: number;
  validationErrorAfter: number;
  overrides: ApplicationProfileOverrides;
}

/** Scene labels are identifiers, not timestamps: manually captured filenames may have inaccurate times. */
export interface LookApplicationProfile {
  source: 'video-fit';
  videoId: string;
  fitFrame: string;
  validationFrame: string;
  validationView: 'left' | 'right' | 'open';
  fitErrorBefore: number;
  fitErrorAfter: number;
  validationErrorBefore: number;
  validationErrorAfter: number;
  overrides: ApplicationProfileOverrides;
  /** Optional color for rendering the video look only; the selected product's shade remains unchanged. */
  lookHex?: string;
  geometry?: ZoneGeometry;
  /** Lip looks also need a separate open-mouth comparison in addition to the angle view. */
  lipOpenValidation?: { frame: string; errorBefore: number; errorAfter: number };
}

export interface ZoneSetting {
  hex: string;
  /** Set only on a lip oil / balm product. */
  care?: ZoneCare;
  /** Second color of a two-tone eyeshadow: fades in at the outer corner and along the lower lash line. */
  hexTo?: string;
  /** Eyeshadow glitter traits estimated from the product name (lib/shadowFinishes glitterTraitsOf). */
  particle?: ShadowParticle;
  /** 0..1 */
  intensity: number;
  texture: Texture;
  geometry?: ZoneGeometry;
  applicationProfile?: ApplicationProfileOverrides;
}

export interface ArRenderCommand {
  zone?: MakeupZone;
  commandId: string;
  renderSeq: number;
  rendererId: string;
  makeup: MakeupState;
  kind?: 'command' | 'restore';
  restoreId?: string;
}

export type ArRenderResult = Pick<ArRenderCommand, 'commandId' | 'renderSeq' | 'rendererId'> & {
  status: 'rendered' | 'failed';
  kind?: 'command' | 'restore';
  restoreId?: string;
};

/** Zones added after the first three are optional, so looks saved without them still load. */
export interface MakeupState {
  lip: ZoneSetting | null;
  blush: ZoneSetting | null;
  eyeshadow: ZoneSetting | null;
  eyeliner?: ZoneSetting | null;
  mascara?: ZoneSetting | null;
  highlighter?: ZoneSetting | null;
  contour?: ZoneSetting | null;
  brow?: ZoneSetting | null;
  foundation?: ZoneSetting | null;
  /** Lip oil / balm layer worn over `lip` (or over the bare lip). Its `care` field says which and how much colour may show. */
  lipCare?: ZoneSetting | null;
}

export interface VideoProductMapping {
  mappingVerified?: boolean;
  catalogProductId?: string;
  catalogShadeId?: string;
  catalogOptionId?: string;
  catalogOptionSource?: string;
}

export interface ProductVideo {
  source: 'celebrity' | 'style';
  id: string;
  title: string;
  channelName: string;
  celebrityId?: string;
  shadeId?: string;
}

export interface CelebrityVideoProduct extends VideoProductMapping {
  number: number;
  category: string;
  zone: string;
  brand: string;
  name: string;
  option: string;
  reviewStatus: string;
  sourceType: string;
}

export interface CelebrityVideo {
  id: string;
  celebrityId: string;
  number: number;
  startSeconds: number;
  linkStatus: 'metadata_available' | 'needs_review';
  title: string;
  channelName: string;
  products: CelebrityVideoProduct[];
}

export interface StyleLookProduct extends VideoProductMapping {
  number: number;
  brand: string;
  name: string;
  option: string;
  category: string;
  zone: string;
  reviewStatus: string;
}

export interface StyleLook {
  recipe?: ReviewedStyleRecipe;
  id: string;
  title: string;
  group: string;
  tag: string;
  videoUrl: string;
  products: StyleLookProduct[];
}

/** Reviewed consultation instructions; not AR geometry or product efficacy evidence. */
export interface ReviewedProductUsage {
  stepOrder: number;
  productId: string;
  shadeId: string;
  evidenceId: string;
  source: string;
}

export interface ReviewedStyleRecipe {
  productUsages?: ReviewedProductUsage[];
  lookId: string;
  kind: 'video';
  version: string;
  reviewStatus: 'verified';
  reviewerId: string;
  source: string;
  evidenceId: string;
  synthetic: boolean;
  features: string[];
  steps: { order: number; zone: MakeupZone; title: string; description: string; guideKey?: MakeupZone | null }[];
}

export interface CelebLook {
  id: string;
  title: string;
  /** Inspiration label, e.g. "Inspired by K-pop idol stage looks". Not an endorsement. */
  inspiration: string;
  description: string;
  thumbnailUrl: string;
  /** YouTube search query used to fetch live tutorials for this look. */
  tutorialQuery: string;
  items: LookItem[];
  makeup: MakeupState;
  colorLinks?: ColorLink[];
  /** The look's key zones, shown first and marked in the AR panel (all other zones stay as the look sets them). */
  heroZones?: MakeupZone[];
  /** The order the look is put on (how-to pictures and the camera guide); zones left out follow in the default order. */
  stepOrder?: MakeupZone[];
  tags: string[];
}

export interface Store {
  id: string;
  name: string;
  address: string;
  district: string;
  lat: number;
  lng: number;
  hours: string;
  phone?: string;
  pickupAvailable: boolean;
}

export interface CartEventSource {
  ownerId: string;
  eventId: string;
}

export interface CartItem {
  /** Exact sale identity, independent of AR shade. */
  optionId?: string;
  productId: string;
  shadeId?: string;
  quantity: number;
  addedFromLookId?: string;
  arCartSources?: (CartEventSource | null)[];
  skincareCartSources?: (CartEventSource | null)[];
  cartRecommendationSources?: (CartEventSource | null)[];
}

export interface CartRecommendationCandidate {
  candidateId: string;
  productId: string;
  shadeId: string;
  makeupZone: 'lip' | 'blush';
  position: number;
  originalRank: number;
  policyVersion: string;
  arRequestId?: string | null;
}

export interface CartRecommendations {
  cartVisitId: string;
  candidates: CartRecommendationCandidate[];
}

export interface ShoppingListLine {
  productId: string;
  shadeId?: string;
  quantity: number;
  unitPriceKRW: number;
  brand: string;
  name: string;
  nameKo: string;
  shadeName?: string;
}

/** Saved in-store shopping list (shown to store staff). Stored on device only. */
export interface ShoppingList {
  id: string;
  createdAt: string;
  storeId?: string;
  lines: ShoppingListLine[];
  totalKRW: number;
}

export interface YoutubeVideo {
  videoId: string;
  title: string;
  channelTitle: string;
  thumbnailUrl: string;
  publishedAt: string;
}

/** A verified YouTube-backed look. Product data stays empty until an administrator verifies it. */
export type VideoAnalysisStatus = 'registered' | 'metadata_unavailable' | 'metadata_ready';
export type ProductMappingStatus = 'unreviewed' | 'no_verified_products' | 'mapped';
export type LookProductStatus = 'verified_used' | 'unverified' | 'similar';

export interface IdolVideo {
  id: string;
  videoId: string;
  youtubeUrl: string;
  startSeconds: number;
  title: string;
  channelName: string;
  thumbnailUrl: string;
  description: string | null;
  publishedAt: string | null;
  makeupLookId: string;
  analysisStatus: VideoAnalysisStatus;
  productMappingStatus: ProductMappingStatus;
}

export interface IdolLookProduct {
  id: string;
  makeupZone: MakeupZone;
  status: LookProductStatus;
  productId: string | null;
  shadeId: string | null;
  sourceType: string | null;
  sourceUrl: string | null;
  evidenceText: string | null;
  verified: boolean;
  similarityScore: number | null;
  recommendationReason: string | null;
}

export interface IdolLook {
  id: string;
  displayName: string;
  styleDescription: string;
  isPublished: boolean;
  video: IdolVideo;
  products: IdolLookProduct[];
  arSettings: MakeupState;
}

export interface ShoppingOffer {
  title: string;
  mallName: string;
  priceKRW: number;
  imageUrl: string;
  link: string;
}

export interface ProductOffers {
  configured: boolean;
  offers: ShoppingOffer[];
}

export type SimilarReason = 'close_color' | 'same_texture' | 'same_category';

export interface SimilarShadeMatch {
  productId: string;
  shadeId: string;
  /** CIEDE2000 distance between official shade colors. */
  deltaE: number;
  reasons: SimilarReason[];
}

/** `GET /api/shades/similar`: ranked by official colors, not by the AR camera image. */
export interface SimilarShadesResponse {
  source: { productId: string; shadeId: string; hex: string; makeupZone: MakeupZone };
  matches: SimilarShadeMatch[];
  products: Product[];
}

export interface YoutubeSearchResult {
  configured: boolean;
  videos: YoutubeVideo[];
}

/** Product reference returned by the authenticated VISHUE chat service. */
export interface ChatProductRef {
  id: string;
  brand: string;
  name: string;
  category: string;
}

export type RecentChatMessage = { id: string; role: 'user' | 'assistant'; text: string };
export type PendingClarification = {
  id: string; missingSlot: 'product' | 'shade'; productId?: string | null;
  resultSetId: string; createdRequestId: string; createdStateVersion: number; expiresAt: number;
  ingredientConditions: { ingredientName: string; operator: 'includes' | 'excludes' }[];
};

export type KnowledgeEvidence = {
  id: string; documentId: number; chunkId: string; title: string; sourceFileId: number;
  sourceVersion: string; blockOrder: number; startUtf16: number; endUtf16: number;
  sourceLocator: Record<string, unknown>; quote: string; relevance: 'essential' | 'support';
};

export type KnowledgeReply = {
  status: 'answered' | 'partial' | 'insufficient_evidence' | 'error';
  claims: { claim: string; citations: string[] }[];
  evidence: KnowledgeEvidence[];
  findings: {
    index: number; label: 'SUPPORTED' | 'OVERGENERALIZED' | 'CONTRADICTED' | 'UNSUPPORTED';
    reason: string;
  }[];
  limitations: string;
};

export type ChatBaseProductType = 'foundation' | 'cushion';
export type OptionPriceBasis = 'current_offer' | 'catalog_reference' | 'collected_snapshot';
export interface ChatOptionSearch {
  schemaVersion: 1;
  limitations?: string[];
  effectiveRequest?: {
    query: string; category?: Product['category'] | null; productIds?: string[] | null;
    productType?: ChatBaseProductType | null;
    optionScope?: { productId: string; shadeId?: string | null; optionId?: string | null }[] | null;
    texture?: 'matte' | null; maxPriceKRW?: number | null; priceBasis: OptionPriceBasis;
    ingredientConditions: { ingredientName: string; operator: 'includes' | 'excludes' }[];
    fragranceFree: boolean; moisturizing: boolean; unsupportedConditions: string[];
  } | null;
  checkedAt?: string | null;
  status: 'SUCCESS' | 'PARTIAL' | 'ERROR';
  items: {
    productId: string; shadeId: string | null; optionId: string; optionName?: string | null; sourceVersion: string;
    productType?: ChatBaseProductType | null;
    group: 'ELIGIBLE' | 'REFERENCE_ONLY' | 'EXCLUDED'; synthetic: boolean;
    ingredientEntryCount?: number | null; ingredientIdentityCount?: number | null;
    checks: { condition: string; verdict: IngredientVerdict; reason: string;
      ingredientName?: string | null; operator?: 'includes' | 'excludes' | null;
      evidenceId?: string | null; sourceVersion?: string | null;
      sourceRef?: string | null; reviewRef?: string | null; observedAt?: string | null; reviewedAt?: string | null;
      ingredientCoverage?: 'full' | 'partial' | 'unknown' | null;
      normalizationStatus?: 'verified' | 'unverified' | null;
      reviewStatus?: 'verified' | 'unreviewed' | 'rejected' | null; limitations?: string[];
      textureBasis?: 'product_name' | 'review_survey' | 'review_ai' | 'catalog_metadata' | 'official_reviewed' | null; textureCode?: string | null }[];
    price?: { requestedBasis: OptionPriceBasis; observedBasis: 'catalog_reference' | 'collected_snapshot';
      observedAtRaw?: string | null; limitations?: string[];
      amountKRW: number; observedAt?: string | null; checkedAt: string; sourceRef: string; sourceVersion: string } | null;
  }[];
  products: Product[];
  checkedScope: { candidateProducts: number; candidateOptions: number; checkedOptions: number;
    unidentifiedOptions: number; exhaustive: boolean; stoppedReason: 'COMPLETE' | 'PRODUCT_LIMIT' | 'WORK_LIMIT' | 'TIMEOUT' | 'INGREDIENT_CONFIRMATION'; errors: number };
  excludedCount: number; omittedCount: number;
}

export interface CompoundConsultation {
  planVersion: number;
  goal: {
    goals: import('./skincare').CareGoal[];
    maxPriceKRW?: number | null;
    excludedIngredients: string[];
    wantsKnowledge: boolean;
    wantsProducts: boolean;
    fragranceFree: boolean;
    unsupportedConditions: string[];
  };
  options: {
    candidate: {
      rank: number; productId: string; optionId: string; optionName: string;
      productName: string; brand: string; hasShades: boolean; dataVersion?: string | null;
      ingredientCodes: string[];
      reasons?: import('./skincare').HybridMatch['reasons'];
    };
    outcome: 'eligible' | 'excluded' | 'unknown' | 'failed';
    verification?: ChatOptionSearch['items'][number] | null;
    reason?: string | null;
  }[];
  batches: {
    productIds: string[];
    scope?: ChatOptionSearch['checkedScope'] | null;
    reason?: string | null;
    request?: ChatOptionSearch['effectiveRequest'];
    status?: string | null;
    omittedCount?: number;
    excludedCount?: number;
    limitations?: string[];
    ingredientResolutions?: {
      ingredientName: string; operator: 'includes' | 'excludes';
      status: 'resolved' | 'literal' | 'unresolved' | 'ambiguous' | 'unverified_alias' | 'unsupported_group' | 'conflict';
      canonicalName?: string | null; suggestions: string[];
    }[];
  }[];
  limitations: string[];
}

export interface OwnedLookOptionDisplay {
  selections: { productId: string; shadeId?: string | null; optionId: string;
    productName: string; brand: string; shadeName: string }[];
  batches: ChatOptionSearch[];
  failedProductIds: string[];
}

export interface InputGuardContext {
  sessionId: string;
  sessionToken: string;
  version: number;
  expiresAt: number;
}

export interface InputGuardArSource {
  arSessionId: string;
  revision: number;
  sourceFingerprint: string;
  expiresAt: number;
}

export interface InputGuardMarker {
  decision: 'ALLOW' | 'ALLOW_WITH_CAUTION' | 'BLOCK' | 'CLARIFY' | 'REDIRECT' | 'SAFETY_GUIDE' | 'UNAVAILABLE';
  contextEligible: boolean;
}

export interface ChatResponse {
  guardContext?: InputGuardContext;
  inputGuard?: InputGuardMarker;
  consultation?: {
    status: 'completed' | 'partial' | 'waiting_user' | 'failed' | 'cancelled' | 'pending';
    hasPendingInput: boolean;
    displaySelectionRequired: boolean;
    displayChoices: { taskId: string; label: string }[];
    selectedTaskId?: string | null;
  };
  ownedLookOptions?: OwnedLookOptionDisplay;

  compound?: CompoundConsultation | null;
  conversation?: { id: string; version: number; turnId: string; persistenceStatus: 'stored' };
  memoryProposal?: ChatMemoryProposal | null;
  appliedMemories?: ChatAppliedMemory[];
  knowledge?: KnowledgeReply;
  deviceAction?: 'skin_report_type';
  optionSearch?: ChatOptionSearch;
  pendingClarification?: PendingClarification | null;
  styleRecipe?: ChatStyleRecipe;
  styleCandidates?: ChatStyleCandidate[];
  styleConditions?: ChatStyleCondition[];
  styleContext?: ChatStyleContext;
  styleStatus?: 'ready' | 'clarification' | 'not_found' | 'error' | 'unsupported';
  answer: string;
  products: ChatProductRef[];
  chatContext?: BeautyChatContext;
  resultType?: 'recommendations' | 'product_detail' | 'clarification' | 'empty';
  evidence?: ChatProductEvidence[];
  ingredientResults?: ChatIngredientResult[];
  ingredientComparison?: ChatIngredientComparison;
  fragranceSearchSummary?: { checked: number; total: number; verifiedProductIds: string[] };
  sessionStatus?: 'stored' | 'unchanged' | 'unavailable';
}

export interface ChatMemoryProposal {
  proposalId: string;
  version: number;
  kind: 'preference' | 'profile' | 'owned_product';
  value: string;
  consentScope: 'future_consultations';
  expiresAt: string;
}

export interface ChatMemory {
  id: string;
  kind: 'preference' | 'profile' | 'owned_product';
  value: string;
  version: number;
  consentScope: 'future_consultations';
  schemaVersion?: 2;
  key?: StructuredMemoryKey;
  editableValue?: string;
  choices?: [string, string][];
}

export interface ChatMemorySettings {
  enabled: boolean;
  version: number;
  noticeAcknowledged: boolean;
  memorySetRevision: string;
}

export type StructuredMemoryKey = 'skin.type' | 'makeup.color' | 'makeup.finish' | 'inventory.product';

export type ChatAppliedMemory = {
  memoryId: string;
  version: number;
} & (
  | { key: 'makeup.finish'; tool: 'catalog.search_products'; field: 'texture'; applicationKind: 'ranking' }
  | { key: 'skin.type'; tool: 'skincare.recommend'; field: 'skinType'; applicationKind: 'candidate_selection' }
  | {
      key: 'makeup.color'; tool: 'catalog.search_products'; field: 'shadeColorFamily'; applicationKind: 'ranking';
      matches: { productId: string; shadeId: string; basis: 'measured' | 'user_verified' | 'estimated' | 'catalog_name' }[];
    }
  | {
      key: 'inventory.product'; tool: 'catalog.search_products'; field: 'productId'; applicationKind: 'candidate_filter';
      action: 'include' | 'exclude'; productId: string; shadeId?: string;
    }
);

export interface ChatMemoryProposalItem {
  itemId: string;
  key: StructuredMemoryKey;
  kind: ChatMemory['kind'];
  version: number;
  status: 'pending' | 'deferred';
  value: Record<string, string>;
  displayValue: string;
  previousDisplayValue?: string | null;
  editableValue: string;
  choices: [string, string][];
}

export interface ChatMemoryProposalGroup {
  groupId: string;
  conversationId: string;
  expiresAt: string;
  items: ChatMemoryProposalItem[];
}

export type ChatMemoryDecision = { itemId: string; expectedVersion: number } & (
  { action: 'approve'; confirmed: true } | { action: 'defer' | 'reject' }
);

export interface ChatStyleCandidate {
  kind: 'video' | 'catalog';
  lookId: string;
  title: string;
  tags: string[];
  match?: string | null;
  matchType?: 'exact' | 'related';
  topic?: string | null;
}

export interface ChatStyleCondition {
  slot: 'occasion' | 'mood' | 'eyes' | 'lips' | 'sparkle' | 'color' | 'finish';
  value: string;
}

/** Ephemeral progress hint. The server reloads content and checks recipe identity/version. */
export interface ChatStyleContext {
  kind: 'video' | 'catalog';
  lookId: string;
  recipeId?: string | null;
  recipeVersion?: string | null;
  currentStep: number;
}

export interface ChatStyleRecipe {
  lookId: string;
  sourceLookId: string;
  kind: 'video' | 'catalog';
  recipeId: string;
  recipeVersion: string;
  title: string;
  basis: 'reviewed_recipe' | 'catalog_settings' | 'video_metadata';
  reviewStatus: 'verified' | 'unreviewed' | 'not_applicable';
  productUsageTrusted?: boolean;
  productQuestion?: boolean;
  videoAnalyzed: false;
  synthetic: boolean;
  source: string;
  evidenceId?: string | null;
  features: string[];
  steps: { order: number; zone: MakeupZone; title: string; description?: string | null; guideKey?: MakeupZone | null }[];
  currentStep: number;
  products: { label: string; zone: string; productId?: string | null; shadeId?: string | null;
    optionId?: string | null; optionName?: string | null; optionSource?: string | null; consultationZone?: string | null;
    mappingStatus: 'verified' | 'product_only' | 'unknown' | 'invalid' | 'unavailable'; catalogValid: boolean; arEligible: boolean; productUsages?: ReviewedProductUsage[] }[];
  arEligible: boolean;
  reason: 'reviewed_recipe' | 'catalog_settings' | 'video_not_analyzed' | 'no_steps' | 'recipe_changed';
  makeup?: Partial<MakeupState> | null;
}

/** Bearer capability: keep in request state, never display or record in analytics. */
export interface ChatSessionRef {
  sessionId: string;
  sessionToken: string;
  resultSetId: string;
  stateVersion: number;
  expiresAt: number;
}

export interface ChatIngredientComparison {
  currentProductId: string;
  targetProductId: string;
  currentShadeId?: string | null;
  targetShadeId?: string | null;
  awaiting: 'current' | 'target';
}

export interface ChatScreenContext {
  optionId?: string | null;
  ingredientComparison?: ChatIngredientComparison;
  screenId?: string | null;
  productId?: string | null;
  shadeId?: string | null;
  lookId?: string | null;
  styleId?: string | null;
}

export type IngredientVerdict = 'MATCH' | 'NOT_MATCH' | 'UNKNOWN' | 'ERROR';
export interface IngredientIdentity {
  mfdsIngredientId: number;
  nameKo: string;
  sourceHash: string;
  matchMethod: 'standard_name' | 'english_name' | 'official_synonym' | 'exact_name' |
    'amount_suffix_exact' | 'amount_suffix_synonym' | 'manual';
  ruleVersion?: string | null;
  reviewedBy?: string | null;
  reviewedAt?: string | null;
}

export interface ChatIngredientCondition {
  productId: string;
  shadeId: string | null;
  optionId: string | null;
  condition: 'ingredient';
  ingredientName: string;
  operator: 'includes' | 'excludes';
  verdict: IngredientVerdict;
  reason: string;
  evidenceId?: string | null;
  synthetic?: boolean;
  queryIdentity?: IngredientIdentity | null;
}

export interface ChatIngredientResult {
  productId: string;
  shadeId: string | null;
  shadeName?: string | null;
  optionId?: string | null;
  status: 'ok' | 'unknown' | 'error';
  verdict: IngredientVerdict;
  mappingStatus: 'reproduced' | 'directly_reviewed' | 'candidate' | 'ambiguous' | 'unmapped' | 'mismatch';
  ingredientCoverage: 'full' | 'partial' | 'unknown';
  reviewStatus: 'verified' | 'unreviewed' | 'rejected';
  normalizationStatus: 'verified' | 'unverified';
  ingredients: { name: string; sequence: number | null; identity?: IngredientIdentity | null }[];
  source?: string | null;
  collectedAt?: string | null;
  collectedAtRaw?: string | null;
  reviewedAt?: string | null;
  reviewRef?: string | null;
  sourceVersion?: string | null;
  sourceFingerprint?: string | null;
  generatorVersion?: string | null;
  evidenceId?: string | null;
  reason: string;
  issues?: string[];
  conditions?: ChatIngredientCondition[];
  synthetic?: boolean;
}

export interface BeautyChatFilters {
  productType?: ChatBaseProductType | null;
  optionSearch?: boolean;
  unsupportedConditions?: string[];
  priceBasis?: OptionPriceBasis | null;
  texture?: 'matte' | null;
  category: ProductCategory | null;
  maxPriceKRW: number | null;
  fragranceFree: boolean;
  moisturizing: boolean;
  query: string;
  ingredientConditions?: { ingredientName: string; operator: 'includes' | 'excludes' }[];
}

/** Ephemeral, client-carried context. The server revalidates all IDs and product facts. */
export interface BeautyChatContext {
  optionScope?: { productId: string; shadeId: string | null; optionId: string | null }[] | null;
  version: 1;
  issuedAt: number;
  filters: BeautyChatFilters;
  candidateIds: string[];
  scopeIds: string[];
  selectedProductId: string | null;
  selectedOptionId?: string | null;
  shadeSelections?: Record<string, string>;
  session?: ChatSessionRef;
}

export interface ChatProductEvidence {
  productId: string;
  source: 'catalog_api';
  ingredientCoverage: 'key_only' | 'unknown';
  fragranceStatus: 'unknown';
}

export interface AuthUser {
  id: string;
  email: string | null;
}

export interface TermsStatus {
  /** Terms version the server currently requires. */
  version: string;
  agreedVersion: string | null;
  agreedAt: string | null;
}

export interface MeResponse {
  user: AuthUser;
  terms: TermsStatus;
}

export interface ApiErrorBody {
  error: string;
  code?: string;
}

export interface RewardCoupon {
  id: string;
  expiresAt: string;
  status: 'available' | 'reserved' | 'used' | 'expired';
  reservedOrderId: string | null;
}

export interface RewardWallet {
  stamps: number;
  goal: number;
  checkedToday: boolean;
  refreshAt: string;
  coupons: RewardCoupon[];
}

export interface CreateOrderResponse {
  orderId: string;
  amount: number;
  checkoutUrl: string;
  localCheckoutPath?: string | null;
}

export interface OrderStatusResponse {
  orderId: string;
  status: 'pending' | 'paid' | 'canceled';
}

export interface ProductOption {
  productId: string;
  optionId: string;
  name: string;
  priceKRW: number | null;
  priceBasis: 'collected_snapshot';
  observedAt: string | null;
  sourceUrl: string | null;
  image: { url: string; kind: 'option' | 'color_chip' | 'color_compare' } | null;
  arShadeId: string | null;
}
