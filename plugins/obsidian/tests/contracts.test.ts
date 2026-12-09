import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import {
  isApprovalCard,
  isErrorResponse,
  isSyncReport,
  isTurnResponse,
} from "../src/api/contracts";

const fixtures = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../../../shared/fixtures",
);

function load(name: string): unknown {
  return JSON.parse(readFileSync(path.join(fixtures, name), "utf8")) as unknown;
}

describe("fixtures canónicos", () => {
  it("valida los cuatro archivos reales", () => {
    expect(isApprovalCard(load("approval_card.json"))).toBe(true);
    expect(isTurnResponse(load("turn_response.json"))).toBe(true);
    expect(isSyncReport(load("sync_report.json"))).toBe(true);
    expect(isErrorResponse(load("error_response.json"))).toBe(true);
  });

  it("rechaza un payload malformado", () => {
    const card = load("approval_card.json");
    expect(isApprovalCard({ ...asRecord(card), extra: true })).toBe(false);
    expect(isApprovalCard({ command_id: "solo" })).toBe(false);
    expect(isSyncReport({ added: 1.5, updated: 0, deleted: 0, unchanged: 0 })).toBe(false);
    expect(isErrorResponse({ code: "CONFLICT" })).toBe(false);
    expect(isTurnResponse({ reply: "hola", cards: [], sources: [], pruning: {} })).toBe(false);
  });
});

function asRecord(value: unknown): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new Error("fixture inesperado");
  }
  const record: Record<string, unknown> = {};
  for (const [key, item] of Object.entries(value)) {
    record[key] = item;
  }
  return record;
}
