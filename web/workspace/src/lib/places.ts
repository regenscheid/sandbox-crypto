// SPDX-License-Identifier: MIT
/**
 * Where the reader was on each page they left, for Back and Forward (App.svelte). A view
 * reads what it shows after it mounts, so the browser's own scroll restoration finds
 * nothing to scroll yet. Here a page's place is taken as it is left, and the page brought
 * back to it once its content is there, a frame at a time, until the reader does something
 * or some seconds have passed. A link followed afresh brings nothing back.
 *
 * The place of a history entry is kept in this tab's storage, under a number in the entry's
 * state: how each box of the page was scrolled, and what a view keeps of its own (`keep`).
 * They hold IDs, numbers and the names of tabs, never the page's text.
 */

/** The boxes a page scrolls in; the window never does. The chat's is not one of them: what
 * it shows grows at both ends, and it keeps its own place (chatPlace.ts). */
const BOXES = ['#workspace-content', '.pane-content', '.ledger-list-pane', '.document-inspector'];
/** How long a page's content is waited for. */
const WAIT_MS = 10_000;
/** The places kept, those left last. */
const MAX_PLACES = 50;
const STORE = 'sandbox-science:places:1';

/** How a box was scrolled: how far, how tall what it holds was, and what took most of it.
 * That is named by the way there, each step a child's number, and began `at` pixels below
 * the box's top. */
interface Scrolled {
  top: number;
  height: number;
  path: number[];
  at: number;
}
/** The place of one history entry. */
interface Place {
  boxes: Record<string, Scrolled>;
  parts: Record<string, unknown>;
}
/** A box on its way back: its item once known for certain, and how the last frame left it. */
interface Returning {
  was: Scrolled;
  item: Element | null;
  seen: { top: number; height: number } | null;
}

const boxOf = (name: string): HTMLElement | undefined =>
  [...document.querySelectorAll<HTMLElement>(name)].find((box) => box.clientHeight > 0);

const scrolls = (box: HTMLElement | undefined): box is HTMLElement =>
  box !== undefined && box.scrollHeight > box.clientHeight;

const topIn = (box: Element, item: Element): number =>
  item.getBoundingClientRect().top - box.getBoundingClientRect().top;

/** How a box is scrolled now; null for one with nothing to scroll. Its item is what takes
 * most of the screen, down to the first that begins there. */
function look(box: HTMLElement | undefined): Scrolled | null {
  if (!scrolls(box)) return null;
  const found: Scrolled = { top: box.scrollTop, height: box.scrollHeight, path: [], at: 0 };
  const frame = box.getBoundingClientRect();
  for (let item: Element = box; found.top > 0;) {
    let most = 0;
    let next = -1;
    [...item.children].forEach((child, index) => {
      const { top, bottom, width } = child.getBoundingClientRect();
      const shown = (Math.min(bottom, frame.bottom) - Math.max(top, frame.top)) * width;
      if (shown > most) [most, next] = [shown, index];
    });
    if (next < 0) break;
    item = item.children[next]!;
    found.path.push(next);
    found.at = Math.round(topIn(box, item));
    if (found.at >= 0) break;
  }
  return found;
}

/** The item at the end of that way, once it is there. */
function follow(box: Element, path: number[]): Element | null {
  let item: Element | undefined = path.length ? box : undefined;
  for (const step of path) item = item?.children[step];
  return item ?? null;
}

function stored(): [number, Place][] {
  try {
    const found: unknown = JSON.parse(sessionStorage.getItem(STORE) ?? '[]');
    return Array.isArray(found) ? (found as [number, Place][]) : [];
  } catch {
    return [];
  }
}

export class Places {
  /** By the number of the history entry, the one left last at the end. */
  readonly #places = new Map(stored());
  /** The entry on screen: its number, and its place when it was come back to. */
  #entry = 0;
  #left: Place | null = null;
  readonly #returning = new Map<string, Returning>();
  #frame = 0;
  readonly #parts = new Map<string, () => unknown>();
  /** Numbers given out: a reload goes on above those of before it. */
  #next = Date.now();

  /** Follow the address: `show` is called at each change of it, once the place on the page
   * left is taken, so that no page is measured or scrolled for another. */
  follow(show: () => void): () => void {
    this.#enter();
    const listening = new AbortController();
    const { signal } = listening;
    // Browsers tell of a move by both, in this order; the second finds nothing new.
    for (const type of ['popstate', 'hashchange'])
      window.addEventListener(
        type,
        () => {
          this.#moved();
          show();
        },
        { signal },
      );
    for (const type of ['wheel', 'pointerdown', 'keydown'])
      window.addEventListener(
        type,
        (event) => {
          if (this.#returning.size && this.#movesOn(event)) this.#stop();
        },
        { signal, capture: true, passive: true },
      );
    return () => {
      this.#stop();
      listening.abort();
    };
  }

  /** What a view kept of its own under that name, when Back or Forward came to it. */
  kept<T>(part: string): T | null {
    return (this.#left?.parts[part] as T | undefined) ?? null;
  }

  /** Have a view keep something of its own under that name: `take` is called as the page is
   * left. Returns what ends it. */
  keep(part: string, take: () => unknown): () => void {
    this.#parts.set(part, take);
    return () => {
      if (this.#parts.get(part) === take) this.#parts.delete(part);
    };
  }

  /** Whether the box an element is in is being brought back to its place: a link's target
   * is not scrolled to then. */
  holds(element: Element): boolean {
    return [...this.#returning.keys()].some((name) => element.closest(name) !== null);
  }

  /** The entry's number in its state, beside whatever else is kept there. */
  #enter(): boolean {
    const known: unknown = (history.state as { place?: unknown } | null)?.place;
    if (typeof known === 'number') {
      this.#entry = known;
      return true;
    }
    this.#entry = this.#next++;
    history.replaceState({ ...history.state, place: this.#entry }, '');
    return false;
  }

  #moved(): void {
    if ((history.state as { place?: unknown } | null)?.place === this.#entry) return;
    this.#leave();
    this.#left = this.#enter() ? (this.#places.get(this.#entry) ?? null) : null;
    for (const [name, was] of Object.entries(this.#left?.boxes ?? {}))
      this.#returning.set(name, { was, item: null, seen: null });
    const until = performance.now() + WAIT_MS;
    if (this.#returning.size) this.#frame = requestAnimationFrame(() => this.#bring(until));
  }

  #leave(): void {
    // What was not yet brought back, or read again, is as it was left before.
    const place: Place = { boxes: {}, parts: { ...this.#left?.parts } };
    for (const name of BOXES) {
      const box = this.#returning.get(name)?.was ?? look(boxOf(name));
      if (box) place.boxes[name] = box;
    }
    for (const [part, take] of this.#parts) place.parts[part] = take();
    this.#stop();
    this.#places.delete(this.#entry);
    this.#places.set(this.#entry, place);
    for (const oldest of this.#places.keys())
      if (this.#places.size > MAX_PLACES) this.#places.delete(oldest);
    try {
      sessionStorage.setItem(STORE, JSON.stringify([...this.#places]));
    } catch {
      // Without storage the places last until the page is loaded again.
    }
  }

  /** Bring each box back to its place, as far as its content is there, and hold it there. */
  #bring(until: number): void {
    for (const [name, back] of this.#returning) {
      const { was, seen } = back;
      const box = boxOf(name);
      if (!box) continue;
      // At the same height it was the reader who scrolled it, by its scroll bar or a search.
      if (seen?.height === box.scrollHeight && Math.abs(seen.top - box.scrollTop) > 1) {
        this.#release(name);
        continue;
      }
      // The browser would hold an item of its own choice, such as a row of a list beside it.
      box.style.setProperty('overflow-anchor', 'none');
      const item = back.item?.isConnected ? back.item : follow(box, was.path);
      // While less is there than was, what is still to come may move the item's number.
      if (box.scrollHeight >= was.height) back.item = item;
      let to = box.scrollTop;
      if (item) to += topIn(box, item) - was.at;
      else if (box.scrollHeight - box.clientHeight >= was.top) to = was.top;
      if (Math.abs(to - box.scrollTop) >= 1) box.scrollTop = to;
      back.seen = { top: box.scrollTop, height: box.scrollHeight };
    }
    if (performance.now() > until) this.#stop();
    else if (this.#returning.size) this.#frame = requestAnimationFrame(() => this.#bring(until));
  }

  /** Whether something the reader did moves them on. A key held with a modifier, a mouse's
   * Back button and the end of a sideways swipe may be what brought them here, and a wheel
   * over a page that is not there yet moves nothing. */
  #movesOn(event: Event): boolean {
    if (event instanceof KeyboardEvent) return !(event.altKey || event.ctrlKey || event.metaKey);
    if (!(event instanceof WheelEvent)) return (event as PointerEvent).button <= 2;
    if (Math.abs(event.deltaX) > Math.abs(event.deltaY)) return false;
    return [...this.#returning.keys()].some((name) => scrolls(boxOf(name)));
  }

  #stop(): void {
    cancelAnimationFrame(this.#frame);
    for (const name of this.#returning.keys()) this.#release(name);
  }

  /** Leave a box where it is, to the reader and to the browser's own scroll anchoring. */
  #release(name: string): void {
    this.#returning.delete(name);
    for (const box of document.querySelectorAll<HTMLElement>(name))
      box.style.removeProperty('overflow-anchor');
  }
}

export const places = new Places();
