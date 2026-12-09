/** Vista lateral. Tarjetas y chat. No muta el vault. */

import { ItemView, Notice, type WorkspaceLeaf } from "obsidian";

import { AssistantApiError } from "../api/client";
import {
  hasPruningOmissions,
  type ApprovalCard,
  type CardsList,
  type PruningReport,
  type SourceCitation,
} from "../api/contracts";
import type OkfAssistantPlugin from "../main";
import { renderApprovalCard, renderReconciling } from "./card_renderer";

export const ASSISTANT_VIEW_TYPE = "okf-assistant-view";

type Tab = "cards" | "chat";

export class AssistantView extends ItemView {
  private readonly plugin: OkfAssistantPlugin;
  private tab: Tab = "cards";
  private cards: CardsList = { pending: [], reconciling: [] };
  private scopeValue: string;
  private draft = "";
  private reply = "";
  private pruning: PruningReport | null = null;
  private sources: SourceCitation[] = [];
  private freshCards: ApprovalCard[] = [];

  constructor(leaf: WorkspaceLeaf, plugin: OkfAssistantPlugin) {
    super(leaf);
    this.plugin = plugin;
    this.scopeValue = plugin.settings.defaultScope;
  }

  getViewType(): string {
    return ASSISTANT_VIEW_TYPE;
  }

  getDisplayText(): string {
    return "OKF Assistant";
  }

  getIcon(): string {
    return "bot";
  }

  async onOpen(): Promise<void> {
    await this.refreshCards();
  }

  showCards(): void {
    this.tab = "cards";
    void this.refreshCards();
  }

  private async refreshCards(): Promise<void> {
    try {
      this.cards = await this.plugin.client().cards();
    } catch (error) {
      this.notice(error);
    }
    this.paint();
  }

  private paint(): void {
    const root = this.contentEl;
    root.empty();
    const tabs = root.createDiv({ cls: "okf-tabs" });
    this.tabButton(tabs, "cards", "Tarjetas");
    this.tabButton(tabs, "chat", "Chat");
    if (this.tab === "cards") {
      this.paintCards(root);
      return;
    }
    this.paintChat(root);
  }

  private tabButton(parent: HTMLElement, tab: Tab, label: string): void {
    const button = parent.createEl("button", {
      text: label,
      cls: this.tab === tab ? "is-active" : "",
    });
    button.addEventListener("click", () => {
      this.tab = tab;
      this.paint();
    });
  }

  private paintCards(root: HTMLElement): void {
    const refresh = root.createEl("button", { text: "Refrescar" });
    refresh.addEventListener("click", () => {
      void this.refreshCards();
    });
    if (this.cards.pending.length === 0) {
      root.createDiv({ cls: "okf-muted", text: "No hay tarjetas pendientes." });
    }
    for (const card of this.cards.pending) {
      renderApprovalCard(root, card, {
        onApprove: () => {
          void this.approve(card.command_id);
        },
        onReject: () => {
          void this.reject(card.command_id);
        },
      });
    }
    for (const item of this.cards.reconciling) {
      renderReconciling(root, item, () => {
        void this.reconcile(item.command_id);
      });
    }
  }

  private paintChat(root: HTMLElement): void {
    const scopeLabel = root.createDiv({ text: "Scope" });
    scopeLabel.setText("Scope");
    const scope = root.createEl("input", { type: "text" });
    scope.value = this.scopeValue;
    scope.addEventListener("change", () => {
      this.scopeValue = scope.value;
    });
    const sync = root.createEl("button", { text: "Sync" });
    sync.addEventListener("click", () => {
      void this.sync(root);
    });
    const message = root.createEl("textarea");
    message.value = this.draft;
    message.addEventListener("change", () => {
      this.draft = message.value;
    });
    const send = root.createEl("button", { text: "Enviar" });
    send.addEventListener("click", () => {
      this.draft = message.value;
      void this.send();
    });
    if (this.reply !== "") {
      const reply = root.createDiv({ cls: "okf-reply" });
      reply.setText(this.reply);
    }
    if (this.pruning !== null && hasPruningOmissions(this.pruning)) {
      const note = root.createDiv({ cls: "okf-pruning" });
      note.setText(
        `Memoria recortada: ttl=${String(this.pruning.omitted_by_ttl)} hechos=${String(this.pruning.omitted_by_topk_facts)} pasajes=${String(this.pruning.omitted_by_topk_passages)}`,
      );
    }
    for (const source of this.sources) {
      const path = source.source_path;
      const button = root.createEl("button", { cls: "okf-source" });
      button.setText(source.excerpt);
      if (path !== null) {
        button.addEventListener("click", () => {
          void this.app.workspace.openLinkText(path, "", false);
        });
      }
    }
    for (const card of this.freshCards) {
      renderApprovalCard(root, card, {
        onApprove: () => {
          void this.approve(card.command_id);
        },
        onReject: () => {
          void this.reject(card.command_id);
        },
      });
    }
  }

  private async sync(root: HTMLElement): Promise<void> {
    try {
      const report = await this.plugin.client().sync();
      const line = root.createDiv({ cls: "okf-muted" });
      line.setText(
        `Sync +${String(report.added)} ~${String(report.updated)} -${String(report.deleted)}`,
      );
    } catch (error) {
      this.notice(error);
    }
  }

  private async send(): Promise<void> {
    try {
      const response = await this.plugin.client().turn(this.draft, this.scopeValue);
      this.reply = response.reply;
      this.pruning = response.pruning;
      this.sources = response.sources;
      this.freshCards = response.cards;
      this.paint();
    } catch (error) {
      this.notice(error);
    }
  }

  private async approve(commandId: string): Promise<void> {
    try {
      await this.plugin.client().approve(commandId);
      await this.refreshCards();
    } catch (error) {
      this.notice(error);
    }
  }

  private async reject(commandId: string): Promise<void> {
    try {
      await this.plugin.client().reject(commandId, "");
      await this.refreshCards();
    } catch (error) {
      this.notice(error);
    }
  }

  private async reconcile(commandId: string): Promise<void> {
    try {
      await this.plugin.client().reconcile(commandId);
      await this.refreshCards();
    } catch (error) {
      this.notice(error);
    }
  }

  private notice(error: unknown): void {
    const message = error instanceof AssistantApiError ? error.message : "no se pudo hablar con la API";
    new Notice(message);
  }
}
