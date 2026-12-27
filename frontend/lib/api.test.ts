import { afterEach, describe, expect, it, vi } from "vitest";
import { request } from "./api";
import { setDemoKey } from "./demoKey";

afterEach(() => {
  setDemoKey("");
  vi.unstubAllGlobals();
});

describe("request", () => {
  it("sends the demo key on reads, in a header and not the URL", async () => {
    const fetch = vi.fn(async (_url: string, _init?: RequestInit) => new Response("{}"));
    vi.stubGlobal("fetch", fetch);
    setDemoKey("test-key");
    await request("GET", "/api/price-requests/PR-001");
    const [url, init] = fetch.mock.calls[0];
    expect(init?.headers).toMatchObject({ "X-Demo-Key": "test-key" });
    expect(url).not.toContain("test-key");
  });
});
