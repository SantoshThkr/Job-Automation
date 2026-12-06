import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { usePoll } from "@/lib/hooks";

afterEach(() => { cleanup(); vi.useRealTimers(); });

it("keeps the newest recency results when an older request finishes late", async () => {
  let finishOld!: (value: string) => void;
  const old = new Promise<string>((resolve) => { finishOld = resolve; });
  const { result, rerender } = renderHook(({ window }) => usePoll(
    () => window === "all" ? old : Promise.resolve("last 24 hours"), 0, [window],
  ), { initialProps: { window: "all" } });
  rerender({ window: "24h" });
  await waitFor(() => expect(result.current.data).toBe("last 24 hours"));
  await act(async () => { finishOld("old listings"); await old; });
  expect(result.current.data).toBe("last 24 hours");
});

it("clears old-filter data while the newly selected window loads", async () => {
  const pending = new Promise<string>(() => {});
  const { result, rerender } = renderHook(({ window }) => usePoll(
    () => window === "all" ? Promise.resolve("old listings") : pending, 0, [window],
  ), { initialProps: { window: "all" } });
  await waitFor(() => expect(result.current.data).toBe("old listings"));
  rerender({ window: "24h" });
  expect(result.current.data).toBeNull();
  expect(result.current.loading).toBe(true);
});

it("does not start overlapping polls while a response is slow", async () => {
  vi.useFakeTimers();
  let finish!: (value: string) => void;
  const fetcher = vi.fn(() => new Promise<string>((resolve) => { finish = resolve; }));
  const { result, unmount } = renderHook(() => usePoll(fetcher, 50));
  await act(async () => { await vi.advanceTimersByTimeAsync(200); });
  expect(fetcher).toHaveBeenCalledTimes(1);
  await act(async () => { finish("response"); });
  expect(result.current.data).toBe("response");
  await act(async () => { await vi.advanceTimersByTimeAsync(50); });
  expect(fetcher).toHaveBeenCalledTimes(2);
  unmount();
});
