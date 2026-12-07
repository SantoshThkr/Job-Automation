import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "@/lib/api";
import { usePoll } from "@/lib/hooks";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); });

function deferredFetch() {
  const pending: { resolve: (value: Response) => void; signal?: AbortSignal }[] = [];
  const fetch = vi.fn((_path: string, init?: RequestInit) => new Promise<Response>((resolve, reject) => {
    const signal = init?.signal as AbortSignal | undefined;
    pending.push({ resolve, signal });
    signal?.addEventListener("abort", () => reject(new DOMException("cancelled", "AbortError")), { once: true });
  }));
  vi.stubGlobal("fetch", fetch);
  return { fetch, pending };
}

it("coalesces concurrent GETs and releases one subscriber without aborting the other", async () => {
  const { fetch, pending } = deferredFetch();
  const first = new AbortController(); const second = new AbortController();
  const a = api.stats(first.signal).catch((e) => e);
  const b = api.stats(second.signal);
  expect(fetch).toHaveBeenCalledTimes(1);
  first.abort();
  expect((await a).name).toBe("AbortError");
  expect(pending[0].signal?.aborted).toBe(false);
  pending[0].resolve(new Response(JSON.stringify({ applications: 3 }), { status: 200 }));
  expect((await b).applications).toBe(3);
});

it("aborts abandoned work and starts a fresh request for the same path", async () => {
  const { fetch, pending } = deferredFetch(); const controller = new AbortController();
  const a = api.agent(controller.signal).catch((e) => e);
  controller.abort(); expect((await a).name).toBe("AbortError");
  const b = api.agent(); expect(fetch).toHaveBeenCalledTimes(2);
  pending[1].resolve(new Response(JSON.stringify({ alive: false })));
  expect((await b).alive).toBe(false);
});

it("invalidates pending reads when a mutation occurs", async () => {
  const { pending } = deferredFetch();
  const read = api.agent().catch((e) => e);
  const mutation = api.stop();
  expect(pending[0].signal?.aborted).toBe(true);
  pending[1].resolve(new Response(JSON.stringify({ alive: false })));
  await mutation; expect((await read).name).toBe("AbortError");
});

it("aborts hook requests on filter changes and unmount", async () => {
  let signal: AbortSignal | undefined;
  const { rerender, unmount } = renderHook(({ filter }) => usePoll((s) => {
    signal = s; return new Promise<string>(() => {});
  }, 0, [filter]), { initialProps: { filter: "a" } });
  const first = signal; rerender({ filter: "b" }); expect(first?.aborted).toBe(true);
  const second = signal; unmount(); expect(second?.aborted).toBe(true);
});

it("keeps current data and avoids another fetch when only the poll interval changes", async () => {
  const fetcher = vi.fn(async () => "current data");
  const { result, rerender } = renderHook(({ interval }) => usePoll(fetcher, interval), { initialProps: { interval: 4000 } });
  await act(async () => {}); expect(result.current.data).toBe("current data");
  rerender({ interval: 30000 }); expect(result.current.data).toBe("current data");
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it("measures stopped dashboard polling and duplicate GET coalescing with virtual time", async () => {
  vi.useFakeTimers();
  const paths: string[] = [];
  vi.stubGlobal("fetch", vi.fn((path: string, init?: RequestInit) => new Promise<Response>((resolve, reject) => {
    paths.push(path);
    const timer = setTimeout(() => resolve(new Response(JSON.stringify(path.includes("/stats") ? {} : { alive: false }))), 5);
    init?.signal?.addEventListener("abort", () => { clearTimeout(timer); reject(new DOMException("cancelled", "AbortError")); });
  })));
  const { unmount } = renderHook(() => {
    usePoll(api.agent, 3000); usePoll(api.agent, 3000);
    usePoll(api.stats, 30000); usePoll(api.stats, 30000);
    usePoll((s) => api.events(30, s), 30000);
    usePoll((s) => api.runs(8, s), 30000);
    usePoll((s) => api.jobs({ page_size: 8 }, s), 30000);
    usePoll(api.profile, 30000);
  });
  await act(async () => { await vi.advanceTimersByTimeAsync(60010); });
  const after = paths.length;
  const before = [5000, 3000, 4000, 2000, 4000, 15000, 5000, 10000].reduce((n, ms) => n + 1 + Math.floor(60000 / ms), 0);
  expect(before).toBe(122); expect(after).toBe(36);
  console.log("STEP6_POLL_METRICS", JSON.stringify({ before_configured_opportunities: before, after_mock_http_requests: after, virtual_ms: 60000 }));
  unmount();
});
