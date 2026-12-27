import { afterEach, describe, expect, it, vi } from "vitest";
import { PushToTalk } from "./recorder";

afterEach(() => vi.unstubAllGlobals());

describe("PushToTalk", () => {
  it("releases the mic and starts no timer when let go during the permission prompt", async () => {
    const stop = vi.fn();
    let grant!: (s: unknown) => void;
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: () => new Promise((r) => (grant = r)) } });
    const timer = vi.spyOn(globalThis, "setInterval");
    const ptt = new PushToTalk(() => {});
    const started = ptt.start("buyer");
    await ptt.stop();
    grant({ getTracks: () => [{ stop }] });
    await started;
    expect(stop).toHaveBeenCalled();
    expect(timer).not.toHaveBeenCalled();
    timer.mockRestore();
  });
});
