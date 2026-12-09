/** Cliente HTTP. El plugin le pasa `requestUrl`; los tests, un transporte falso. */

import type { AssistantPluginSettings } from "../settings";
import {
  isCardsList,
  isErrorResponse,
  isHealthStatus,
  isMutationRecord,
  isSyncReport,
  isTurnResponse,
  type CardsList,
  type HealthStatus,
  type MutationRecord,
  type SyncReport,
  type TurnResponse,
} from "./contracts";

export interface HttpRequest {
  url: string;
  method: string;
  headers: Record<string, string>;
  body?: string;
}

export interface HttpResponse {
  status: number;
  body: unknown;
}

export interface HttpTransport {
  request(input: HttpRequest): Promise<HttpResponse>;
}

export class AssistantApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "AssistantApiError";
    this.status = status;
    this.code = code;
  }
}

export class AssistantApiClient {
  private readonly settings: AssistantPluginSettings;
  private readonly transport: HttpTransport;

  constructor(settings: AssistantPluginSettings, transport: HttpTransport) {
    this.settings = settings;
    this.transport = transport;
  }

  async health(): Promise<HealthStatus> {
    return this.call("GET", "/health", undefined, isHealthStatus);
  }

  async sync(): Promise<SyncReport> {
    return this.call("POST", "/v1/sync", undefined, isSyncReport);
  }

  async turn(text: string, scope: string): Promise<TurnResponse> {
    const scopes = scope === "" ? null : [scope];
    return this.call(
      "POST",
      "/v1/chat/turns",
      {
        session_id: this.settings.sessionId,
        text,
        scopes,
        origin: "USER",
      },
      isTurnResponse,
    );
  }

  async cards(): Promise<CardsList> {
    return this.call("GET", "/v1/cards", undefined, isCardsList);
  }

  async approve(commandId: string): Promise<MutationRecord> {
    return this.call(
      "POST",
      `/v1/cards/${encodeURIComponent(commandId)}/approve`,
      { actor: this.settings.actor },
      isMutationRecord,
    );
  }

  async reject(commandId: string, reason: string): Promise<MutationRecord> {
    return this.call(
      "POST",
      `/v1/cards/${encodeURIComponent(commandId)}/reject`,
      { actor: this.settings.actor, reason },
      isMutationRecord,
    );
  }

  async reconcile(commandId: string): Promise<MutationRecord> {
    return this.call(
      "POST",
      `/v1/cards/${encodeURIComponent(commandId)}/reconcile`,
      undefined,
      isMutationRecord,
    );
  }

  private async call<T>(
    method: string,
    path: string,
    payload: unknown,
    guard: (value: unknown) => value is T,
  ): Promise<T> {
    const headers: Record<string, string> = {};
    if (payload !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (this.settings.apiToken !== "") {
      headers["X-Assistant-Token"] = this.settings.apiToken;
    }
    const response = await this.transport.request({
      url: joinUrl(this.settings.apiBaseUrl, path),
      method,
      headers,
      ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
    });
    if (response.status >= 400) {
      if (isErrorResponse(response.body)) {
        throw new AssistantApiError(response.status, response.body.code, response.body.message);
      }
      throw new AssistantApiError(response.status, "HTTP", "respuesta de error inválida");
    }
    if (!guard(response.body)) {
      throw new AssistantApiError(response.status, "INVALID", "respuesta inválida");
    }
    return response.body;
  }
}

function joinUrl(base: string, path: string): string {
  const trimmed = base.endsWith("/") ? base.slice(0, -1) : base;
  return `${trimmed}${path}`;
}
