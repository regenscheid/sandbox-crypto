// SPDX-License-Identifier: MIT
/**
 * The place of a reader further up in the conversation (ChatPanel.svelte). What was on
 * screen as the runs above it changed stays where it was until they scroll or press
 * something, while the cards and pictures of the runs added take their heights. Whatever
 * else changes above them, the browser's own scroll anchoring makes up for; what that did
 * shows in where the items are, so nothing is made up for twice.
 */

/** Where an item of the conversation is in its box. */
const topIn = (box: Element, item: Element): number =>
  item.getBoundingClientRect().top - box.getBoundingClientRect().top;

export class ChatPlace {
  /** The items on screen, the lowest first, and where each was; none while none is kept. */
  #items: { item: HTMLElement; top: number }[] = [];
  /** The box when last looked at. */
  #scrollTop = 0;
  #height = 0;

  /** Whether a place is kept. */
  get kept(): boolean {
    return this.#items.length > 0;
  }

  /** Keep what is on screen now where it is. */
  mark(box: HTMLElement): void {
    this.#items = [];
    for (const item of [...box.querySelectorAll<HTMLElement>('.transcript > li')].reverse()) {
      const top = topIn(box, item);
      if (top < box.clientHeight) this.#items.push({ item, top });
      if (top <= 0) break;
    }
    this.#look(box);
  }

  /** The reader moves on, or is taken to the newest output. */
  forget(): void {
    this.#items = [];
  }

  /** The box was scrolled. At another size it was the browser that did, and `keep` is about
   * to be called; at the same one the reader did, by its scroll bar or a search, say. */
  scrolled(box: HTMLElement): void {
    if (box.scrollHeight === this.#height && box.scrollTop !== this.#scrollTop) this.forget();
  }

  /** Scroll the box so that the place is where it was: by how much what is above it grew. */
  keep(box: HTMLElement): number {
    const place = this.#now(box);
    if (!place) return 0;
    const was = this.#scrollTop;
    box.scrollTop += topIn(box, place.item) - place.top;
    this.#look(box);
    return box.scrollTop - was;
  }

  #look(box: HTMLElement): void {
    this.#scrollTop = box.scrollTop;
    this.#height = box.scrollHeight;
  }

  /** The lowest item still there. When none is, a message of the user's that an earlier run
   * was given too, and now shows instead (`shownMessages`): where it shows there. */
  #now(box: HTMLElement): { item: Element; top: number } | null {
    const there = this.#items.find(({ item }) => item.isConnected);
    if (there) return there;
    for (const { item, top } of this.#items) {
      const [message] = item.dataset.messages?.split(' ') ?? [];
      const again = message && box.querySelector(`[data-messages~="${CSS.escape(message)}"]`);
      if (again) return { item: again, top };
    }
    return null;
  }
}
