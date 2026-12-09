/** Transporte por defecto: `requestUrl` de Obsidian, sin CORS de Electron. */

import { requestUrl, type RequestUrlParam, type RequestUrlResponse } from "obsidian";

import { type HttpRequest, type HttpResponse, type HttpTransport } from "./client";

export function obsidianTransport(): HttpTransport {
  return {
    async request(input: HttpRequest): Promise<HttpResponse> {
      const params: RequestUrlParam = {
        url: input.url,
        method: input.method,
        headers: input.headers,
        throw: false,
      };
      if (input.body !== undefined) {
        params.body = input.body;
      }
      const response: RequestUrlResponse = await requestUrl(params);
      return { status: response.status, body: response.json as unknown };
    },
  };
}
