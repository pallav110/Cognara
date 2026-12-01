import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useDispatch } from 'react-redux';
import { connectionsApi } from '../store/api/connectionsApi';
import { normalizeConnectionHealth } from '../utils/connectionHealth';

const DEFAULT_CONCURRENCY = 3;

/**
 * Fetch durable connection health for visible IDs.
 * Uses endpoint.initiate (not shared lazy-trigger) so concurrent IDs do not clobber each other.
 *
 * @param {Array<number|string|null|undefined>} connectionIds
 * @param {{ concurrency?: number, skip?: boolean }} [options]
 */
export function useConnectionHealthMap(connectionIds, options = {}) {
  const concurrency = options.concurrency ?? DEFAULT_CONCURRENCY;
  const skip = options.skip ?? false;
  const dispatch = useDispatch();
  const [healthByConnectionId, setHealthByConnectionId] = useState({});
  const [isLoading, setIsLoading] = useState(false);
  const versionRef = useRef(0);

  // A stable string of the requested ids. The caller passes a fresh array
  // on every render, so the array identity cannot be a memo dependency --
  // only its contents can.
  const idsKey = useMemo(
    () => [...new Set((connectionIds || [])
      .map((id) => Number(id))
      .filter((id) => Number.isFinite(id) && id > 0))]
      .sort((a, b) => a - b)
      .join(','),
    [connectionIds],
  );

  const uniqueIds = useMemo(
    () => (idsKey ? idsKey.split(',').map(Number) : []),
    // `idsKey` is the dependency, not `connectionIds`.
    //
    // `connectionIds` is a fresh array on every render of the caller (it is
    // built with `.map()` over a filtered list), so memoising on it produced
    // a new `uniqueIds` identity on every render. `fetchAll` depends on
    // `uniqueIds`, so it was a new function on every render, so the effect
    // below re-ran on every render, so it set state, so it rendered again --
    // React's "Maximum update depth exceeded".
    //
    // `idsKey` is a string of the same ids, so it only changes when the set
    // of ids actually changes.
    [idsKey],
  );

  const fetchOne = useCallback(async (connectionId, { force = true } = {}) => {
    const id = Number(connectionId);
    if (!Number.isFinite(id) || id <= 0) return null;
    try {
      const result = await dispatch(
        connectionsApi.endpoints.getConnectionHealth.initiate(id, {
          forceRefetch: force,
          subscribe: false,
        }),
      ).unwrap();
      const normalized = normalizeConnectionHealth(result);
      if (normalized) {
        setHealthByConnectionId((prev) => ({ ...prev, [id]: normalized }));
      }
      return normalized;
    } catch {
      return null;
    }
  }, [dispatch]);

  const fetchAll = useCallback(async () => {
    if (skip || uniqueIds.length === 0) {
      setHealthByConnectionId({});
      setIsLoading(false);
      return;
    }

    const runId = ++versionRef.current;
    setIsLoading(true);

    let cursor = 0;
    const workers = Array.from(
      { length: Math.min(concurrency, uniqueIds.length) },
      async () => {
        while (cursor < uniqueIds.length) {
          if (runId !== versionRef.current) return;
          const id = uniqueIds[cursor++];
          try {
            const result = await dispatch(
              connectionsApi.endpoints.getConnectionHealth.initiate(id, {
                forceRefetch: true,
                subscribe: false,
              }),
            ).unwrap();
            if (runId !== versionRef.current) return;
            const normalized = normalizeConnectionHealth(result);
            if (normalized) {
              setHealthByConnectionId((prev) => ({ ...prev, [id]: normalized }));
            }
          } catch {
            // list badges stay quiet on per-id failures
          }
        }
      },
    );

    await Promise.all(workers);
    if (runId === versionRef.current) {
      setIsLoading(false);
    }
  }, [skip, uniqueIds, concurrency, dispatch, idsKey]);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  // Drop entries for IDs no longer in the visible set
  useEffect(() => {
    const allowed = new Set(uniqueIds);
    setHealthByConnectionId((prev) => {
      let changed = false;
      const next = {};
      for (const [key, value] of Object.entries(prev)) {
        const id = Number(key);
        if (allowed.has(id)) next[id] = value;
        else changed = true;
      }
      if (!changed && Object.keys(next).length === Object.keys(prev).length) return prev;
      return next;
    });
  }, [idsKey, uniqueIds]);

  return {
    healthByConnectionId,
    isLoading,
    refetchAll: fetchAll,
    refetchOne: fetchOne,
  };
}
