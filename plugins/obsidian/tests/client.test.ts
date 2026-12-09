import { describe, expect, it } from "vitest";

import { AssistantApiClient, AssistantApiError, type HttpRequest, type HttpTransport } from "../src/api/client";
import { DEFAULT_SETTINGS } from "../src/settings";

const card = {
  command_id: "write-1",
  approved_payload_hash: "abc123",
  expected_sha256: null,
  unified_diff: "+hola\n",
  created_at: "2026-12-09T15:00:00+00:00",
  expires_at: "2026-12-10T15:00:00+00:00",
  consumed_at: null,
};

const mutation = {
  command_id: "write-1",
  task_id: "obsidian-default",
  source_path: "projects/nota.md",
  status: "SUCCEEDED",
  risk: "HIGH",
};

function transport(routes: Record<string, { status: number; body: unknown }>): {
  client: HttpTransport;
  seen: HttpRequest[];
} {
  const seen: HttpRequest[] = [];
  const client: HttpTransport = {
    async request(input: HttpRequest) {
      seen.push(input);
      const found = routes[`${input.method} ${input.url}`];
      if (found === undefined) {
        throw new Error(`sin ruta ${input.method} ${input.url}`);
      }
      return found;
    },
  };
  return { client, seen };
}

describe("AssistantApiClient", () => {
  it("cubre health, sync, turno, tarjetas y no manda token vacío", async () => {
    const mock = transport({
      "GET http://127.0.0.1:18421/health": { status: 200, body: { status: "ok", version: "0.1.0" } },
      "POST http://127.0.0.1:18421/v1/sync": {
        status: 200,
        body: { added: 1, updated: 0, deleted: 0, unchanged: 2 },
      },
      "POST http://127.0.0.1:18421/v1/chat/turns": {
        status: 200,
        body: {
          reply: "propuesta lista",
          cards: [card],
          sources: [
            {
              kind: "passage",
              ref_id: "projects/nota#nota@abc12345",
              source_path: "projects/nota.md",
              excerpt: "hola",
            },
          ],
          pruning: {
            omitted_by_ttl: 0,
            omitted_by_topk_facts: 0,
            omitted_by_topk_passages: 0,
            used_bm25_fallback: false,
          },
        },
      },
      "GET http://127.0.0.1:18421/v1/cards": {
        status: 200,
        body: { pending: [card], reconciling: [] },
      },
      "POST http://127.0.0.1:18421/v1/cards/write-1/approve": { status: 200, body: mutation },
      "POST http://127.0.0.1:18421/v1/cards/write-1/reject": {
        status: 200,
        body: { ...mutation, status: "REJECTED_NO_EFFECT" },
      },
      "POST http://127.0.0.1:18421/v1/cards/write-1/reconcile": {
        status: 200,
        body: { ...mutation, status: "REJECTED_NO_EFFECT" },
      },
    });
    const api = new AssistantApiClient(DEFAULT_SETTINGS, mock.client);
    expect((await api.health()).status).toBe("ok");
    expect((await api.sync()).added).toBe(1);
    const turn = await api.turn("proponé", "personal");
    expect(turn.cards[0]?.command_id).toBe("write-1");
    expect((await api.cards()).pending).toHaveLength(1);
    expect((await api.approve("write-1")).status).toBe("SUCCEEDED");
    expect((await api.reject("write-1", "no")).status).toBe("REJECTED_NO_EFFECT");
    expect((await api.reconcile("write-1")).status).toBe("REJECTED_NO_EFFECT");
    for (const request of mock.seen) {
      expect(request.headers["X-Assistant-Token"]).toBeUndefined();
    }
    const chat = mock.seen.find((item) => item.url.endsWith("/v1/chat/turns"));
    expect(chat?.body).toContain("\"scopes\":[\"personal\"]");
  });

  it("manda el token solo cuando está definido", async () => {
    const mock = transport({
      "GET http://127.0.0.1:18421/v1/cards": { status: 200, body: { pending: [], reconciling: [] } },
    });
    const api = new AssistantApiClient({ ...DEFAULT_SETTINGS, apiToken: "secret" }, mock.client);
    await api.cards();
    expect(mock.seen[0]?.headers["X-Assistant-Token"]).toBe("secret");
  });

  it("mapea 401, 409 y 503 al error tipado", async () => {
    const cases: Array<{ status: number; code: string }> = [
      { status: 401, code: "UNAUTHORIZED" },
      { status: 409, code: "CONFLICT" },
      { status: 503, code: "MUTATION_UNCERTAIN" },
    ];
    for (const item of cases) {
      const mock = transport({
        "POST http://127.0.0.1:18421/v1/cards/write-1/approve": {
          status: item.status,
          body: { code: item.code, message: "falló" },
        },
      });
      const api = new AssistantApiClient(DEFAULT_SETTINGS, mock.client);
      await expect(api.approve("write-1")).rejects.toBeInstanceOf(AssistantApiError);
      try {
        await api.approve("write-1");
      } catch (error) {
        expect(error).toBeInstanceOf(AssistantApiError);
        if (error instanceof AssistantApiError) {
          expect(error.status).toBe(item.status);
          expect(error.code).toBe(item.code);
        }
      }
    }
  });
});
