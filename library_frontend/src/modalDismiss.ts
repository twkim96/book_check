import { useEffect, useRef, type MouseEvent } from "react";

// Open modals in mount order: only the top one reacts to Escape.
const openModals: number[] = [];
let nextModalId = 0;

export type ModalDismissOptions = {
  /** A request is in flight: neither Escape nor the backdrop closes the modal. */
  busy?: boolean;
  /** The modal holds work (a prepared plan): a stray backdrop click must not discard it. */
  keepOnBackdrop?: boolean;
};

/**
 * Close a modal with Escape or a backdrop click, but only the topmost one,
 * never while busy, and never by backdrop while it holds a plan. Spread the
 * returned props on the backdrop element; omit them to disable backdrop close.
 */
export function useModalDismiss(close: () => void, options: ModalDismissOptions = {}) {
  const closeRef = useRef(close);
  const optionsRef = useRef(options);
  closeRef.current = close;
  optionsRef.current = options;
  useEffect(() => {
    const id = ++nextModalId;
    openModals.push(id);
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || openModals.at(-1) !== id) return;
      // Consume the key even while busy so a modal underneath does not close.
      event.preventDefault();
      if (!optionsRef.current.busy) closeRef.current();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      const index = openModals.indexOf(id);
      if (index >= 0) openModals.splice(index, 1);
    };
  }, []);
  return {
    onMouseDown: (event: MouseEvent<HTMLElement>) => {
      if (event.target !== event.currentTarget) return;
      const { busy, keepOnBackdrop } = optionsRef.current;
      if (!busy && !keepOnBackdrop) closeRef.current();
    },
  };
}
