import { useEffect, useRef, useState } from "react";

/**
 * Keep only the newest list request: when filters change quickly, an older
 * response that arrives late must not overwrite the newer one. `pending`
 * stays true while the newest request runs, so a list can show it is
 * refreshing instead of looking current.
 */
export function useLatestRequest() {
  const version = useRef(0);
  const [pending, setPending] = useState(false);
  useEffect(() => () => { version.current += 1; }, []);
  const track = <T,>(request: Promise<T>, onValue: (value: T) => void, onError: (message: string) => void) => {
    const current = ++version.current;
    setPending(true);
    request.then(
      (value) => { if (current === version.current) onValue(value); },
      (reason: unknown) => {
        if (current === version.current) onError(reason instanceof Error ? reason.message : "요청에 실패했습니다.");
      },
    ).finally(() => { if (current === version.current) setPending(false); });
  };
  return { track, pending };
}
