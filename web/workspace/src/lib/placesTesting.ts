// SPDX-License-Identifier: MIT
/** What a browser does as pages are opened, left and come back to, for tests of `places`:
 * happy-dom lays nothing out, and follows no link. */
import { vi } from 'vitest';

/** How much of its content a box shows. */
const VIEW = 400;

const tall = (item: Element): number =>
  item.children.length > 0
    ? [...item.children].reduce((sum, child) => sum + tall(child), 0)
    : Number(item.getAttribute('data-tall') ?? 100);

/** Lay out `box`, which begins 50 pixels down the screen: an element in it is as tall as
 * what it holds, and one that holds none 100 pixels, or its `data-tall`. */
export function layOut(box: HTMLElement): void {
  /** Where an element begins on the screen. */
  function topOf(item: Element): number {
    if (item === box || !box.contains(item)) return 50;
    let top = item.parentElement === box ? 50 - box.scrollTop : topOf(item.parentElement!);
    for (let before = item.previousElementSibling; before; before = before.previousElementSibling)
      top += tall(before);
    return top;
  }
  const height = () => (box.children.length > 0 ? tall(box) : 0);
  const clamped = (to: number) => Math.max(0, Math.min(to, height() - VIEW));
  let top = 0;
  Object.defineProperties(box, {
    clientHeight: { get: () => VIEW },
    scrollHeight: { get: () => Math.max(VIEW, height()) },
    // With less to scroll it is scrolled back and stays there: by a browser in its next
    // frame, here once a test looks.
    scrollTop: { get: () => (top = clamped(top)), set: (to: number) => (top = clamped(to)) },
  });
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    const top = topOf(this);
    return { top, bottom: top + (this === box ? VIEW : tall(this)), width: 600 } as DOMRect;
  });
}

/** Follow a link: its entry is new, without a state, and told of by both events. */
export function followLink(hash: string): void {
  history.pushState(null, '', hash);
  window.dispatchEvent(new PopStateEvent('popstate', { state: null }));
  window.dispatchEvent(new HashChangeEvent('hashchange'));
}
