// SPDX-License-Identifier: MIT
/**
 * Whether the conversation follows its newest output (ChatPanel.svelte): it does from the
 * start, and while the reader is at the bottom or within a few lines of it. Only the reader
 * ends that, by scrolling up, opening a fold or selecting text, and only they begin it
 * again, by scrolling down to the newest output, closing the fold or asking for the latest.
 * What makes the conversation longer or shorter does neither. Nothing here touches the
 * page: each call is given the box's geometry, and the panel scrolls it.
 */

/** A scrolling box's geometry, as its element has it. */
export interface Box {
  readonly scrollTop: number;
  readonly scrollHeight: number;
  readonly clientHeight: number;
}

/** How far from the newest output still counts as following it: a few lines. */
export const FOLLOW_SLACK = 72;

/** Where the newest output is: as far as the box scrolls. */
const end = (box: Box): number => Math.max(0, box.scrollHeight - box.clientHeight);

export class ChatScroll {
  #following: boolean;
  /** Where the newest output was when last looked at, and where the box was scrolled to. */
  #end = 0;
  #top = 0;

  /** `following` is false for a reader who comes back to a place further up. */
  constructor(following = true) {
    this.#following = following;
  }

  /** Whether new output keeps the bottom in view; otherwise Jump to latest shows. */
  get following(): boolean {
    return this.#following;
  }

  /** Whether the size is another than when last looked at. The element's sizes are whole
   * pixels; what was added above is not. */
  #resized(box: Box): boolean {
    return Math.abs(end(box) - this.#end) >= 1;
  }

  /**
   * The box was scrolled. A reader who follows goes on if they are near where the newest
   * output was when last looked at: what was added since then, and `resized` is still to be
   * told of, is no move of theirs. One further up follows once they scroll down to it. A
   * scroll that comes with another size is the browser's own, as when the conversation got
   * shorter than where they were.
   */
  scrolled(box: Box): void {
    const { scrollTop } = box;
    if (this.#following)
      this.#following = Math.min(this.#end, end(box)) - scrollTop <= FOLLOW_SLACK;
    else if (scrollTop > this.#top && !this.#resized(box))
      this.#following = end(box) - scrollTop <= FOLLOW_SLACK;
    this.#top = scrollTop;
  }

  /**
   * The conversation or its box changed size: where to scroll, or null to leave it. It is
   * left while text is selected or the reader is setting out upwards (`held`), and no longer
   * followed once the newest output is out of reach.
   */
  resized(box: Box, held = false): number | null {
    this.#top = box.scrollTop;
    if (!this.#resized(box)) return null;
    this.#end = end(box);
    if (this.#following && !held) return this.#end;
    this.#following &&= this.#end - box.scrollTop <= FOLLOW_SLACK;
    return null;
  }

  /**
   * The reader opened or closed a fold. What it holds is theirs to read, however short it
   * is and whenever it arrives, so nothing is followed from then on; closed, it is again if
   * they are near the newest output. The press itself moves nothing.
   */
  folded(box: Box, open: boolean): void {
    const near = end(box) - box.scrollTop <= FOLLOW_SLACK;
    if (near) this.#end = end(box);
    this.#following = !open && (near || this.#following);
  }

  /** What is above the reader grew by `height`, and the box was scrolled as far: they are
   * where they were, and so is the newest output. */
  grewAbove(height: number): void {
    this.#end += height;
    this.#top += height;
  }

  /** Follow the newest output again, as Jump to latest and sending do: where to scroll. */
  latest(box: Box): number {
    this.#following = true;
    this.#end = end(box);
    return this.#end;
  }
}
