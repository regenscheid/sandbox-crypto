// SPDX-License-Identifier: MIT
/**
 * Show an element inside another one, elsewhere on the page, while its component keeps it:
 * the comment form a document's comments own, drawn beside the selected text in the
 * editor (`DocumentComments.svelte`). The element moves back when the target goes, and
 * leaves the page with its component.
 */
export function portal(node: HTMLElement, target: HTMLElement | null) {
  const home = node.parentNode;
  const after = node.nextSibling;
  const place = (into: HTMLElement | null) => {
    if (into) into.append(node);
    else if (home && node.parentNode !== home) home.insertBefore(node, after);
  };
  place(target);
  return {
    update(into: HTMLElement | null) {
      place(into);
    },
    destroy() {
      node.remove();
    },
  };
}

/** Where a comment form is drawn beside a selection: in `host`, at its coordinates. */
export interface CommentPlace {
  host: HTMLElement;
  top: number;
  left: number;
}
