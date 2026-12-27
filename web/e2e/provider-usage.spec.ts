import { randomUUID } from "node:crypto";
import type { components } from "../src/api/contracts";
import { ACCOUNT_API as API } from "./account-resources";
import { accountToken, enterAccountCredentials } from "./current-account";
import { liveUsage } from "./live-usage";
import { expect, test } from "./test";

type Schema = components["schemas"];

// Explicit selection keeps both providers out of ordinary @llm runs.
for (const backend of ["claude-code", "antigravity-cli"] as const) {
  if (process.env.OCTOPUS_E2E_USAGE_PROVIDER !== backend) continue;
  test(`${backend} reports personal usage across consecutive inputs @llm`, async ({ page, request }) => {
    test.setTimeout(240_000);
    const usage = await liveUsage(request, backend);
    const headers = { Authorization: "Bearer " + accountToken() };
    await page.goto("/");
    await enterAccountCredentials(page);
    const agents = await request.get(API + "/agents", { headers });
    expect(agents.ok()).toBe(true);
    const octo = (await agents.json() as Schema["AgentRead"][]).find(a => a.name === "Octo")!;
    const settings = backend === "antigravity-cli"
      ? { defaults_source: "backend", model: "gemini-4-hydrogen", reasoning_effort: "low" } : {};
    const created = await request.post(API + "/sessions", { headers,
      data: { agent_id: octo.id, name: "Usage E2E " + randomUUID(), backend, ...settings },
    });
    expect(created.status()).toBe(201);
    const session: Schema["SessionInfo"] = await created.json();
    expect(session).toMatchObject({ backend, ...settings });
    const url = API + "/sessions/" + session.id + "/submissions";
    async function send(content: string) {
      const data = { content, client_request_id: randomUUID(), expected_backend: backend };
      const sent = await request.post(url, { headers, data });
      expect(sent.ok()).toBe(true);
      expect((await sent.json()).accepted).toBe(true);
      const receipt = async (): Promise<Schema["ClientSubmissionStatus"]> => {
        const r = await request.get(url + "/" + data.client_request_id, { headers });
        expect(r.ok()).toBe(true);
        return r.json();
      };
      await expect.poll(async () => (await receipt()).execution.state, { timeout: 90_000 }).toBe("done");
      const final = await receipt();
      expect(final.outcome?.status).toBe("success");
      return final;
    }
    const first = await send("Reply only with amber. Do not use tools or delegate.");
    await usage.afterTurn(1);
    const second = await send("Ignore this padding: " + "plain text ".repeat(300) +
      "Reply only with blue. Do not use tools or delegate.");
    expect(second.request_id).not.toBe(first.request_id);
    if (backend === "antigravity-cli") {
      const [a, b] = [first, second].map(s => s.execution.native_inputs?.find(p => p.transport === "antigravity-acp"));
      expect(a?.thread_id).toBeTruthy();
      expect(a?.connection_generation).toBeTruthy();
      expect(b?.thread_id).toBe(a?.thread_id);
      expect(b?.connection_generation).toBeTruthy();
      expect(b?.connection_generation).not.toBe(a?.connection_generation);
      expect([a?.state, b?.state]).toEqual(["accepted", "accepted"]);
    }
    await usage.afterTurn(2);
    await usage.verify(page);
  });
}
