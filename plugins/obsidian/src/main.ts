/** Plugin de Obsidian. La escritura del vault queda en la API local. */

import { Notice, Plugin, PluginSettingTab, Setting, type App } from "obsidian";

import { AssistantApiClient, AssistantApiError } from "./api/client";
import { obsidianTransport } from "./api/obsidian_transport";
import { DEFAULT_SETTINGS, mergeSettings, type AssistantPluginSettings } from "./settings";
import { ASSISTANT_VIEW_TYPE, AssistantView } from "./views/assistant_view";

export default class OkfAssistantPlugin extends Plugin {
  settings: AssistantPluginSettings = { ...DEFAULT_SETTINGS };

  async onload(): Promise<void> {
    await this.loadSettings();
    this.registerView(ASSISTANT_VIEW_TYPE, (leaf) => new AssistantView(leaf, this));
    this.addRibbonIcon("bot", "OKF Assistant", () => {
      void this.activateView();
    });
    this.addCommand({
      id: "open-assistant",
      name: "Open Assistant",
      callback: () => {
        void this.activateView();
      },
    });
    this.addCommand({
      id: "sync-vault",
      name: "Sync Vault",
      callback: () => {
        void this.syncVault();
      },
    });
    this.addCommand({
      id: "review-pending-cards",
      name: "Review Pending Cards",
      callback: () => {
        void this.reviewCards();
      },
    });
    this.addSettingTab(new AssistantSettingTab(this.app, this));
  }

  client(): AssistantApiClient {
    return new AssistantApiClient(this.settings, obsidianTransport());
  }

  async loadSettings(): Promise<void> {
    this.settings = mergeSettings(await this.loadData());
  }

  async saveSettings(): Promise<void> {
    await this.saveData(this.settings);
  }

  async activateView(): Promise<void> {
    const existing = this.app.workspace.getLeavesOfType(ASSISTANT_VIEW_TYPE);
    const first = existing[0];
    if (first !== undefined) {
      await this.app.workspace.revealLeaf(first);
      return;
    }
    const leaf = this.app.workspace.getRightLeaf(false);
    if (leaf === null) {
      return;
    }
    await leaf.setViewState({ type: ASSISTANT_VIEW_TYPE, active: true });
    await this.app.workspace.revealLeaf(leaf);
  }

  async reviewCards(): Promise<void> {
    await this.activateView();
    for (const leaf of this.app.workspace.getLeavesOfType(ASSISTANT_VIEW_TYPE)) {
      if (leaf.view instanceof AssistantView) {
        leaf.view.showCards();
      }
    }
  }

  async syncVault(): Promise<void> {
    try {
      const report = await this.client().sync();
      new Notice(`Sync +${String(report.added)} ~${String(report.updated)} -${String(report.deleted)}`);
    } catch (error) {
      const message = error instanceof AssistantApiError ? error.message : "no se pudo sincronizar";
      new Notice(message);
    }
  }
}

class AssistantSettingTab extends PluginSettingTab {
  private readonly plugin: OkfAssistantPlugin;

  constructor(app: App, plugin: OkfAssistantPlugin) {
    super(app, plugin);
    this.plugin = plugin;
  }

  display(): void {
    const { containerEl } = this;
    containerEl.empty();
    containerEl.createEl("h2", { text: "OKF Assistant" });
    this.text("API", "apiBaseUrl");
    this.text("Token", "apiToken");
    this.text("Sesión", "sessionId");
    this.text("Scope", "defaultScope");
    this.text("Actor", "actor");
  }

  private text(name: string, key: keyof AssistantPluginSettings): void {
    new Setting(this.containerEl)
      .setName(name)
      .addText((field) => {
        field.setValue(this.plugin.settings[key]).onChange((value) => {
          this.plugin.settings[key] = value;
          void this.plugin.saveSettings();
        });
      });
  }
}
