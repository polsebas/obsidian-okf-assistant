/** Paneles de tarjeta. Solo `createEl` / `textContent`. */

import type { ApprovalCard, MutationRecord } from "../api/contracts";

export interface CardActions {
  onApprove: () => void;
  onReject: () => void;
}

export function renderApprovalCard(
  parent: HTMLElement,
  card: ApprovalCard,
  actions: CardActions,
): void {
  const panel = parent.createDiv({ cls: "okf-card" });
  const title = panel.createDiv();
  const badge = title.createSpan({ cls: "okf-badge okf-badge-PREPARED" });
  badge.setText("PREPARED");
  title.createSpan({ text: "Tarjeta" });
  const command = panel.createDiv({ cls: "okf-meta" });
  command.setText(card.command_id);
  const expires = panel.createDiv({ cls: "okf-muted" });
  expires.setText(card.expires_at);
  renderDiff(panel, card.unified_diff);
  const buttons = panel.createDiv({ cls: "okf-actions" });
  const approve = buttons.createEl("button", { text: "Aprobar" });
  approve.addEventListener("click", actions.onApprove);
  const reject = buttons.createEl("button", { text: "Rechazar" });
  reject.addEventListener("click", actions.onReject);
}

export function renderReconciling(
  parent: HTMLElement,
  item: MutationRecord,
  onReconcile: () => void,
): void {
  const panel = parent.createDiv({ cls: "okf-card" });
  const title = panel.createDiv();
  const badge = title.createSpan({ cls: `okf-badge okf-badge-${item.status}` });
  badge.setText(item.status);
  const command = panel.createDiv({ cls: "okf-meta" });
  command.setText(item.command_id);
  const path = panel.createDiv();
  path.setText(item.source_path);
  const button = panel.createEl("button", { text: "Reconciliar" });
  button.addEventListener("click", onReconcile);
}

export function renderDiff(parent: HTMLElement, unifiedDiff: string): void {
  const block = parent.createDiv({ cls: "okf-diff" });
  for (const line of unifiedDiff.split("\n")) {
    const row = block.createDiv({ cls: diffClass(line) });
    row.setText(line);
  }
}

function diffClass(line: string): string {
  if (line.startsWith("@@")) {
    return "okf-diff-hunk";
  }
  if (line.startsWith("+") && !line.startsWith("+++")) {
    return "okf-diff-add";
  }
  if (line.startsWith("-") && !line.startsWith("---")) {
    return "okf-diff-del";
  }
  return "okf-diff-context";
}
