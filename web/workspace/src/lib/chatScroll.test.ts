// SPDX-License-Identifier: MIT
import { describe, expect, it } from 'vitest';
import { ChatScroll, FOLLOW_SLACK, type Box } from './chatScroll';

/** A box of 400 pixels, at a scroll position in a conversation of some height. */
const box = (scrollTop: number, scrollHeight = 1000, clientHeight = 400): Box => ({
  scrollTop,
  scrollHeight,
  clientHeight,
});

/** A conversation of 1,000 pixels, with the reader at its newest output: position 600. */
function shown(): ChatScroll {
  const scroll = new ChatScroll();
  expect(scroll.resized(box(0))).toBe(600);
  return scroll;
}

/** The same, with the reader further up. */
function further(): ChatScroll {
  const scroll = shown();
  scroll.scrolled(box(100));
  expect(scroll.following).toBe(false);
  return scroll;
}

describe('following the newest output', () => {
  it('starts there, and goes on as the conversation or its box changes size', () => {
    const scroll = shown();
    expect(scroll.following).toBe(true);
    expect(scroll.resized(box(600, 1400))).toBe(1000);
    expect(scroll.resized(box(1000, 1400, 300))).toBe(1100);
    expect(scroll.resized(box(1100, 1400, 300))).toBeNull();
  });

  it('does not start for a reader who comes back to a place further up', () => {
    const scroll = new ChatScroll(false);
    expect(scroll.resized(box(0))).toBeNull();
    expect(scroll.following).toBe(false);
    scroll.scrolled(box(600));
    expect(scroll.following).toBe(true);
  });

  it('counts a few lines above the end as being there, and no more', () => {
    const scroll = shown();
    scroll.scrolled(box(600 - FOLLOW_SLACK));
    expect(scroll.following).toBe(true);
    scroll.scrolled(box(600 - FOLLOW_SLACK - 1));
    expect(scroll.following).toBe(false);
    expect(scroll.resized(box(600 - FOLLOW_SLACK - 1, 1400))).toBeNull();
    scroll.scrolled(box(1000, 1400));
    expect(scroll.following).toBe(true);
  });

  it('takes no output for a move of the reader, though the scroll is told of first', () => {
    const scroll = shown();
    scroll.scrolled(box(590, 1400));
    expect(scroll.resized(box(590, 1400))).toBe(1000);
    // Nor does it take the browser's own scroll, past the old end, for one to the new end.
    const up = further();
    up.scrolled(box(700, 3000));
    expect(up.following).toBe(false);
    // A reader who does scroll up as output arrives has stopped following.
    scroll.scrolled(box(800, 1800));
    expect(scroll.resized(box(800, 1800))).toBeNull();
  });

  it('goes on as the conversation gets shorter', () => {
    const scroll = shown();
    // A card at the foot is answered and goes: the browser scrolls back, and tells of it first.
    scroll.scrolled(box(400, 800));
    expect(scroll.following).toBe(true);
    expect(scroll.resized(box(400, 800))).toBe(400);
    expect(scroll.resized(box(400, 1200))).toBe(800);
  });

  it('is not begun by a conversation that gets shorter, only by the reader', () => {
    const scroll = further();
    // The card at the foot folds: near the end now, then as far down as the box scrolls.
    expect(scroll.resized(box(100, 540))).toBeNull();
    expect(scroll.following).toBe(false);
    expect(scroll.resized(box(60, 460))).toBeNull();
    scroll.scrolled(box(60, 460));
    expect(scroll.following).toBe(false);
    // The same, when the browser's scroll back is told of before the new size.
    const other = further();
    other.scrolled(box(60, 460));
    expect(other.resized(box(60, 460))).toBeNull();
    expect(other.following).toBe(false);
    expect(other.resized(box(60, 1000))).toBeNull();
    other.scrolled(box(590));
    expect(other.following).toBe(true);
  });

  it('ends with a fold they open, however little it holds, until they close it', () => {
    const scroll = shown();
    // A line now, and the rest once it is read.
    scroll.folded(box(600, 1040), true);
    expect(scroll.following).toBe(false);
    expect(scroll.resized(box(600, 1040))).toBeNull();
    expect(scroll.resized(box(600, 1500))).toBeNull();
    // Closed again: they follow from there, and the press itself moves nothing.
    scroll.folded(box(600, 1040), false);
    expect(scroll.following).toBe(true);
    expect(scroll.resized(box(600, 1040))).toBeNull();
    expect(scroll.resized(box(600, 1200))).toBe(800);
    // One closed further up begins nothing, and one closed as output arrives ends nothing.
    const up = further();
    up.folded(box(100), false);
    expect(up.following).toBe(false);
    scroll.scrolled(box(800, 1200));
    scroll.folded(box(800, 1900), false);
    expect(scroll.resized(box(800, 1900))).toBe(1500);
  });

  it('begins again near the end only for a scroll down', () => {
    const scroll = shown();
    scroll.folded(box(600, 1050), true);
    expect(scroll.resized(box(600, 1050))).toBeNull();
    scroll.scrolled(box(590, 1050));
    expect(scroll.following).toBe(false);
    // Nor for the scroll that keeps their place under what came in above them.
    scroll.grewAbove(500);
    scroll.scrolled(box(1090, 1550));
    expect(scroll.following).toBe(false);
    scroll.scrolled(box(1100, 1550));
    expect(scroll.following).toBe(true);
  });

  it('goes on over selected text only while the newest output is near', () => {
    const scroll = shown();
    expect(scroll.resized(box(600, 1000 + FOLLOW_SLACK), true)).toBeNull();
    expect(scroll.following).toBe(true);
    expect(scroll.resized(box(600, 1400), true)).toBeNull();
    expect(scroll.following).toBe(false);
    expect(scroll.resized(box(600, 1000), true)).toBeNull();
    expect(scroll.following).toBe(false);
  });

  it('takes nothing added above the reader for new output', () => {
    const scroll = shown();
    scroll.scrolled(box(570));
    scroll.grewAbove(2000.4);
    expect(scroll.resized(box(2570, 3000))).toBeNull();
    // What came at the foot meanwhile is.
    expect(scroll.resized(box(2570, 3200))).toBe(2800);
  });

  it('resumes when asked to go to the newest output', () => {
    const scroll = further();
    expect(scroll.latest(box(100))).toBe(600);
    expect(scroll.following).toBe(true);
    expect(scroll.resized(box(600, 1400))).toBe(1000);
  });
});
