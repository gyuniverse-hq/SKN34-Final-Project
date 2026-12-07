export type Role = "admin" | "viewer";
export interface Staff {
  userId: string;
  email: string | null;
  role: Role;
}
export type Status =
  "pending" | "paid" | "preparing" | "shipped" | "delivered" | "canceled";
export interface Order {
  id: string;
  userId: string;
  amountKRW: number;
  orderName: string;
  status: Status;
  createdAt: string | null;
  paidAt: string | null;
  paymentKey: string | null;
  nextStatuses: Status[];
  lines?: {
    id: number;
    productId: string;
    productName: string;
    shadeId: string | null;
    quantity: number;
    unitPriceKRW: number;
  }[];
}
export interface Page<T> {
  items: T[];
  nextCursor: string | null;
}
export interface Shade {
  id: string;
  name: string;
  hex: string;
  measureMethod: string | null;
  colorSource: string | null;
  colorConfidence: number | null;
}
export interface Product {
  id: string;
  name: string;
  brand: string;
  category: string;
  priceKRW: number;
  isVisible: boolean;
  stock: number | null;
  shadeCount: number;
  measurementMethods: string[];
  shades?: Shade[];
}
export interface Estimate {
  estimate: number | null;
  low: number | null;
  high: number | null;
  n: number;
}
export type Factor =
  "total" | "texture" | "shading" | "gloss" | "boundary" | "adhesion";
export interface PairedComparison {
  previousRendererCommit: string;
  method: "face-paired-bootstrap";
  totalDelta: Estimate;
}
export interface EvalSummary {
  factors: Record<Factor, Estimate>;
  reliability: {
    raterCount: number;
    icc21: number | null;
    icc2k: number | null;
    normalizedIcc: number | null;
    alpha: number | null;
  };
  mdc95: number | null;
  finishes: { label: string; total: Estimate }[];
  mouths: { label: string; total: Estimate }[];
  itaBins: { label: string; total: Estimate }[];
  correlations: { metric: string; spearman: number | null }[];
  vlmVerdict: string;
  unmeasured: string[];
}
export interface EvalRun {
  id: string;
  kind: "human" | "bench" | "judge";
  createdAt: string;
  rendererCommit: string;
  rendererDirty: boolean;
  rubricVersion: string;
  metricVersion: string;
  benchmarkSha256: string;
  summaryJson: EvalSummary & {
    pairedComparison?: PairedComparison | null;
    codeMetrics?: { metric: string; value: Estimate }[];
  };
}
export interface Audit {
  id: string;
  actorUserId: string | null;
  action: string;
  targetType: string;
  targetId: string;
  beforeJson: unknown;
  afterJson: unknown;
  requestId: string;
  createdAt: string;
}

export type TechMetricId = "delta_e" | "ssim" | "mae" | "miou" | "lpips";
export interface TechnicalMetricItem {
  value: number | null;
  bareValue: number | null;
  beatsBare: boolean | null;
  passLine: number | null;
  verdict: "pass" | "fail" | "report_only";
  method?: string | null;
}
export interface LipTriadEval {
  id: string;
  retainedImages: boolean;
  technical: {
    criteriaVersion: string;
    overall: "pass" | "fail" | "report_only";
    items: Record<string, TechnicalMetricItem>;
  };
  naturalness: {
    criteriaVersion: string;
    scores: Record<string, number>;
    mean: number;
    briefReason: string;
    model: string | null;
  };
}

export interface LipEvalRater {
  id: number;
  label: string;
}
export interface LipEvalSlot {
  raterId: number;
  label: string;
  hasBare: boolean;
  hasReal: boolean;
  hasAr: boolean;
  readyForAr: boolean;
  scored: boolean;
  technical: LipTriadEval["technical"] | null;
  naturalness: LipTriadEval["naturalness"] | null;
  scoredAt: string | null;
  imageUrls: { bare: string | null; real: string | null; ar: string | null };
}
export interface LipEvalAggregate {
  scoredCount: number;
  finalized: boolean;
  naturalnessMean: number | null;
  technicalOverallPassRate: number | null;
  metricMeans: Record<string, number> | null;
}
export interface LipEvalProduct {
  id: string;
  brand: string;
  name: string;
  shade: string;
  sortOrder: number;
  aggregate: LipEvalAggregate;
  slots: LipEvalSlot[];
  raters?: LipEvalRater[];
  lastScore?: {
    raterId: number;
    technical: LipTriadEval["technical"];
    naturalness: LipTriadEval["naturalness"];
    retainedImages: boolean;
  } | null;
}
export interface LipEvalProductList {
  items: LipEvalProduct[];
  raters: LipEvalRater[];
}

export interface OpsRecommendations {
  arPaletteMode: string;
  arPaletteExperiment: string | null;
  cartRecommendationExperiment: string | null;
  fromAt?: string | null;
  toAt?: string | null;
  counts: {
    recommendationImpressions: number;
    skincareEvents: number;
    cartRecommendationVisits: number;
  };
}

export interface OpsExperiments {
  arPaletteMode: "legacy" | "collect" | "model" | "experiment";
  arPaletteExperiment: string;
  cartRecommendationExperiment: string;
  source: "env" | "override";
  updatedAt: string | null;
}

export interface StaffListItem {
  userId: string;
  role: Role;
  createdAt: string;
}

export interface LookCatalogItem {
  lookId: string;
  youtubeId: string;
  videoTitle: string | null;
  lookType: string | null;
  styleGroup: string | null;
  styleTag: string | null;
  catalogTitle: string | null;
  catalogPosition: number | null;
  catalogLinkStatus: string | null;
  isCatalogPublished: boolean;
}

export interface SkincareServingSummary {
  configured: boolean;
  dataVersion: string | null;
  updatedHint: string | null;
  payloadKeys: string[];
  payloadBytes: number | null;
}

export interface MembersSummary {
  membersTotal: number;
  termsVersion: string;
  termsCurrent: number;
  termsOutdated: number;
  attendanceStamps: number;
  rewardCoupons: number;
  skinTrialRun: number;
  skinSubscriptionActive: number;
}

export interface AccountDeletionSummary {
  pending: number;
  inProgress: number;
  retryRequired: number;
  done: number;
  recentErrors: string[];
}

export interface ChatbotSmokeResult {
  ok: boolean;
  status: number | null;
  latencyMs: number | null;
  detail: string | null;
}

interface OpsProbe {
  ok: boolean;
  status: number | null;
}

export interface OpsChatbotTrafficTotals {
  requests: number;
  serverErrors: number;
  averageLatencyMs: number | null;
}

export interface OpsModelUsage {
  status: "ready" | "unconfigured" | "unavailable";
  usage: { calls: number; tokens: number | null; costUsd: number | null } | null;
}

export interface OpsChatbot {
  configured: boolean;
  baseUrl: string | null;
  healthz: OpsProbe | null;
  readyz: OpsProbe | null;
  dependencies: { redis: boolean | null; catalog: boolean | null; llmConfigured: boolean | null } | null;
  runtime: { llmModel: string | null; promptVersions: Partial<Record<"g1" | "knowledge", string>> } | null;
  trafficStatus: "ready" | "unconfigured" | "unavailable";
  traffic: { windowHours: 24; regular: OpsChatbotTrafficTotals; smoke: OpsChatbotTrafficTotals } | null;
  langfuseProjectUrl: string | null;
  error: string | null;
}

export interface OpsMlflowTraining {
  startedAtMs: number;
  status: string | null;
  skipReason: string | null;
  offlineResult: string | null;
  baselineNdcgAt3: number | null;
  candidateNdcgAt3: number | null;
  baselineHitAt1: number | null;
  candidateHitAt1: number | null;
  datasetSha256: string | null;
  modelSha256: string | null;
  baseline: string | null;
  dataAsOf: string | null;
  rows: number | null;
  developmentRows: number | null;
  validationRows: number | null;
  evaluationRows: number | null;
}

export interface OpsMlflow {
  status: "ready" | "unconfigured" | "unavailable";
  training: OpsMlflowTraining | null;
  syntheticTraining: OpsMlflowTraining | null;
  ab: {
    startedAtMs: number;
    experimentId: string | null;
    result: string | null;
    aSessions: number | null;
    bSessions: number | null;
    aPurchaseRate: number | null;
    bPurchaseRate: number | null;
    purchaseLift: number | null;
    start: string | null;
    end: string | null;
    aPurchases: number | null;
    bPurchases: number | null;
    purchaseLiftCiLow: number | null;
    purchaseLiftCiHigh: number | null;
  } | null;
}

export interface OpsMlflowHistory {
  status: OpsMlflow["status"];
  nextPageToken: string | null;
  runs: {
    runId: string;
    source: "db" | "synthetic";
    training: OpsMlflowTraining | null;
    ab: OpsMlflow["ab"];
  }[];
}

export interface SkinEvaluationHistory {
  status: "ready" | "unconfigured" | "unavailable";
  models: {
    version: string;
    report: string;
    results: {
      task: "pore" | "pigmentation" | "wrinkle" | "skin_type_roi" | "acne";
      dataset: string;
      target: string;
      samples: number;
      accuracy: number;
      macroF1: number;
      checkpointSha256: string;
    }[];
  }[];
}

export interface OpsSystem {
  env: string;
  adminEnabled: boolean;
  alembicHead: string | null;
  lipEvalDir: string;
  lipEvalDirExists: boolean;
  llmConfigured: boolean;
  chatbotBaseUrl: string | null;
  corsOriginCount: number;
  mlflowUrl: string | null;
  mlflowHint: string | null;
}
