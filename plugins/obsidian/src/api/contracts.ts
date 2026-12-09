/** Contratos del canal. Las claves coinciden con `shared/fixtures`. */

export interface ApprovalCard {
  command_id: string;
  approved_payload_hash: string;
  expected_sha256: string | null;
  unified_diff: string;
  created_at: string;
  expires_at: string;
  consumed_at: string | null;
}

export interface SourceCitation {
  kind: string;
  ref_id: string;
  source_path: string | null;
  excerpt: string;
}

export interface PruningReport {
  omitted_by_ttl: number;
  omitted_by_topk_facts: number;
  omitted_by_topk_passages: number;
  used_bm25_fallback: boolean;
}

export interface TurnResponse {
  reply: string;
  cards: ApprovalCard[];
  sources: SourceCitation[];
  pruning: PruningReport;
}

export interface SyncReport {
  added: number;
  updated: number;
  deleted: number;
  unchanged: number;
}

export interface ErrorResponse {
  code: string;
  message: string;
}

export interface MutationRecord {
  command_id: string;
  task_id: string;
  source_path: string;
  status: string;
  risk: string;
}

export interface CardsList {
  pending: ApprovalCard[];
  reconciling: MutationRecord[];
}

export interface HealthStatus {
  status: string;
  version: string;
}

const CARD_KEYS = [
  "command_id",
  "approved_payload_hash",
  "expected_sha256",
  "unified_diff",
  "created_at",
  "expires_at",
  "consumed_at",
] as const;

const SOURCE_KEYS = ["kind", "ref_id", "source_path", "excerpt"] as const;

const PRUNING_KEYS = [
  "omitted_by_ttl",
  "omitted_by_topk_facts",
  "omitted_by_topk_passages",
  "used_bm25_fallback",
] as const;

const TURN_KEYS = ["reply", "cards", "sources", "pruning"] as const;
const SYNC_KEYS = ["added", "updated", "deleted", "unchanged"] as const;
const ERROR_KEYS = ["code", "message"] as const;
const MUTATION_KEYS = ["command_id", "task_id", "source_path", "status", "risk"] as const;
const CARDS_KEYS = ["pending", "reconciling"] as const;
const HEALTH_KEYS = ["status", "version"] as const;

export function isApprovalCard(value: unknown): value is ApprovalCard {
  if (!isRecord(value) || !hasExactKeys(value, CARD_KEYS)) {
    return false;
  }
  return (
    isString(value.command_id) &&
    isString(value.approved_payload_hash) &&
    isNullableString(value.expected_sha256) &&
    isString(value.unified_diff) &&
    isString(value.created_at) &&
    isString(value.expires_at) &&
    isNullableString(value.consumed_at)
  );
}

export function isSourceCitation(value: unknown): value is SourceCitation {
  if (!isRecord(value) || !hasExactKeys(value, SOURCE_KEYS)) {
    return false;
  }
  return (
    isString(value.kind) &&
    isString(value.ref_id) &&
    isNullableString(value.source_path) &&
    isString(value.excerpt)
  );
}

export function isPruningReport(value: unknown): value is PruningReport {
  if (!isRecord(value) || !hasExactKeys(value, PRUNING_KEYS)) {
    return false;
  }
  return (
    isInt(value.omitted_by_ttl) &&
    isInt(value.omitted_by_topk_facts) &&
    isInt(value.omitted_by_topk_passages) &&
    typeof value.used_bm25_fallback === "boolean"
  );
}

export function isTurnResponse(value: unknown): value is TurnResponse {
  if (!isRecord(value) || !hasExactKeys(value, TURN_KEYS)) {
    return false;
  }
  return (
    isString(value.reply) &&
    isArrayOf(value.cards, isApprovalCard) &&
    isArrayOf(value.sources, isSourceCitation) &&
    isPruningReport(value.pruning)
  );
}

export function isSyncReport(value: unknown): value is SyncReport {
  if (!isRecord(value) || !hasExactKeys(value, SYNC_KEYS)) {
    return false;
  }
  return (
    isInt(value.added) &&
    isInt(value.updated) &&
    isInt(value.deleted) &&
    isInt(value.unchanged)
  );
}

export function isErrorResponse(value: unknown): value is ErrorResponse {
  if (!isRecord(value) || !hasExactKeys(value, ERROR_KEYS)) {
    return false;
  }
  return isString(value.code) && isString(value.message);
}

export function isMutationRecord(value: unknown): value is MutationRecord {
  if (!isRecord(value) || !hasExactKeys(value, MUTATION_KEYS)) {
    return false;
  }
  return (
    isString(value.command_id) &&
    isString(value.task_id) &&
    isString(value.source_path) &&
    isString(value.status) &&
    isString(value.risk)
  );
}

export function isCardsList(value: unknown): value is CardsList {
  if (!isRecord(value) || !hasExactKeys(value, CARDS_KEYS)) {
    return false;
  }
  return isArrayOf(value.pending, isApprovalCard) && isArrayOf(value.reconciling, isMutationRecord);
}

export function isHealthStatus(value: unknown): value is HealthStatus {
  if (!isRecord(value) || !hasExactKeys(value, HEALTH_KEYS)) {
    return false;
  }
  return isString(value.status) && isString(value.version);
}

export function hasPruningOmissions(report: PruningReport): boolean {
  return (
    report.omitted_by_ttl > 0 ||
    report.omitted_by_topk_facts > 0 ||
    report.omitted_by_topk_passages > 0
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function hasExactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(value);
  if (actual.length !== keys.length) {
    return false;
  }
  return keys.every((key) => Object.prototype.hasOwnProperty.call(value, key));
}

function isString(value: unknown): value is string {
  return typeof value === "string";
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function isInt(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

function isArrayOf<T>(value: unknown, guard: (item: unknown) => item is T): value is T[] {
  return Array.isArray(value) && value.every((item) => guard(item));
}
