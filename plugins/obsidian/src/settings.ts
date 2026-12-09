/** Preferencias del plugin. El token vacío significa API local sin header. */

export interface AssistantPluginSettings {
  apiBaseUrl: string;
  apiToken: string;
  sessionId: string;
  defaultScope: string;
  actor: string;
}

export const DEFAULT_SETTINGS: AssistantPluginSettings = {
  apiBaseUrl: "http://127.0.0.1:18421",
  apiToken: "",
  sessionId: "obsidian-default",
  defaultScope: "personal",
  actor: "obsidian-user",
};

export function mergeSettings(value: unknown): AssistantPluginSettings {
  const settings: AssistantPluginSettings = { ...DEFAULT_SETTINGS };
  if (!isRecord(value)) {
    return settings;
  }
  settings.apiBaseUrl = readString(value, "apiBaseUrl", settings.apiBaseUrl);
  settings.apiToken = readString(value, "apiToken", settings.apiToken);
  settings.sessionId = readString(value, "sessionId", settings.sessionId);
  settings.defaultScope = readString(value, "defaultScope", settings.defaultScope);
  settings.actor = readString(value, "actor", settings.actor);
  return settings;
}

function readString(value: Record<string, unknown>, key: string, fallback: string): string {
  const found = value[key];
  return typeof found === "string" ? found : fallback;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
