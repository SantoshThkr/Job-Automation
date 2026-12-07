"use client";

import { useCallback, useEffect, useRef, useState } from "react";

/** Fetch data and refresh it every `intervalMs` (pauses while the tab is hidden). */
export function usePoll<T>(fetcher: (signal?: AbortSignal) => Promise<T>, intervalMs = 3000, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const fetcherRef = useRef(fetcher);
  const requestId = useRef(0);
  const inFlight = useRef(false);
  const controller = useRef<AbortController | null>(null);
  fetcherRef.current = fetcher;

  const refresh = useCallback(async () => {
    const id = ++requestId.current;
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request;
    inFlight.current = true;
    try {
      const d = await fetcherRef.current(request.signal);
      if (id === requestId.current) {
        setData(d);
        setError(null);
      }
    } catch (e) {
      if (id === requestId.current && !request.signal.aborted && !(e instanceof Error && e.name === "AbortError")) {
        setError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (id === requestId.current) {
        inFlight.current = false;
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    setLoading(true);
    setData(null); // data from old filters must not appear under a new selection
    setError(null);
    refresh();
    return () => {
      ++requestId.current;
      controller.current?.abort();
      inFlight.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refresh, ...deps]);

  useEffect(() => {
    if (intervalMs <= 0) return;
    const timer = setInterval(() => {
      if (!inFlight.current && (typeof document === "undefined" || !document.hidden)) refresh();
    }, intervalMs);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [intervalMs, refresh, ...deps]);

  return { data, error, loading, refresh };
}

/** Wrap an async action with busy/error state. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = useCallback(async <T,>(fn: () => Promise<T>): Promise<T | undefined> => {
    setBusy(true);
    setError(null);
    try {
      return await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return undefined;
    } finally {
      setBusy(false);
    }
  }, []);
  return { busy, error, run, setError };
}
