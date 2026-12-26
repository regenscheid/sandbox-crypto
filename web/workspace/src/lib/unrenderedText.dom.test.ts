// SPDX-License-Identifier: MIT
// A text that cannot be rendered, whatever the reason, shows as written, and the rest of its
// page stays as it is: an error in one reply's rendering used to leave the chat empty.
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ApprovalText from '../views/ApprovalText.svelte';
import ChatRun from '../views/ChatRun.svelte';
import type { RunEvent } from './api-types';
import { NO_MACROS } from './macros';
import { documentParser, forgetResults, parser, renderDocument } from './markdown';
import { reactiveProps } from './reactiveProps.svelte';

const mounted: ReturnType<typeof mount>[] = [];
beforeEach(() => forgetResults());
afterEach(() => {
  vi.restoreAllMocks();
  for (const component of mounted.splice(0)) unmount(component);
  document.body.innerHTML = '';
});

const BAD = 'This one **fails** at <b>\n\n[a]: https://example.org/a "A title"';
const failure = () => new RangeError('Invalid <string> length');
const NOTE =
  'This text could not be rendered (RangeError: Invalid <string> length), ' +
  'so it is shown as written.';

/** The parser fails on each text with `fails` in it, so nothing can read that text. */
function failParsing(which = parser): void {
  const parse = which.parse.bind(which);
  vi.spyOn(which, 'parse').mockImplementation((text, env) => {
    if (text.includes('fails')) throw failure();
    return parse(text, env);
  });
}

/** Only writing such a text's HTML fails, as when it is longer than a string can be. */
function failWriting(which = parser): void {
  const write = which.renderer.render.bind(which.renderer);
  vi.spyOn(which.renderer, 'render').mockImplementation((tokens, options, env) => {
    if (tokens.some((token) => token.content.includes('fails'))) throw failure();
    return write(tokens, options, env);
  });
}

const event = (seq: number, kind: RunEvent['kind'], data: Record<string, unknown>): RunEvent =>
  ({ seq, at: '2026-12-25T10:00:00Z', kind, data, pins: [] }) as RunEvent;

/** Three exchanges, the second with the reply `text`. */
const run = (text: string) => ({
  run: 'r1',
  state: 'ended' as const,
  events: ['The **first**.', text, 'The **last**.'].flatMap((reply, index) => [
    event(2 * index + 1, 'user', { message_id: `m${index}`, text: `Question ${index}` }),
    event(2 * index + 2, 'assistant', { text: reply, tool_calls: [] }),
  ]),
});

describe('a reply that cannot be rendered', () => {
  it.each([
    ['read', failParsing, 'What the rendering hides is not known: the text could not be checked'],
    ['written as HTML', failWriting, 'titled'],
  ])('shows as written when it cannot be %s, and the others as ever', (_, fail, banner) => {
    fail();
    const target = document.createElement('div');
    document.body.append(target);
    const props = reactiveProps({ run: run(BAD) });
    mounted.push(mount(ChatRun, { target, props }));
    flushSync();
    expect(target.querySelectorAll('.user-message')).toHaveLength(3);
    const [first, second, last] = target.querySelectorAll('.assistant-message');
    expect(first!.querySelector('strong')?.textContent).toBe('first');
    expect(second!.querySelector('.markdown .note')?.textContent).toBe(NOTE);
    expect(second!.querySelector('.markdown pre')?.textContent).toBe(BAD);
    expect(second!.querySelector('strong, b')).toBeNull();
    expect(second!.querySelector('.hidden-banner')?.textContent).toContain(banner);
    expect(last!.querySelector('strong')?.textContent).toBe('last');
    // The reply went on, as one that is still being written does.
    props.run = run('This one **is fine** now.');
    flushSync();
    expect(target.querySelectorAll('.assistant-message strong')[1]?.textContent).toBe('is fine');
    expect(target.querySelector('.note')).toBeNull();
  });
});

it('shows a text to approve exactly, and says that what a rendering hides is not known', () => {
  failParsing();
  const target = document.createElement('div');
  mounted.push(mount(ApprovalText, { target, props: { text: BAD, preview: true } }));
  flushSync();
  expect(target.querySelector('pre.exact')?.textContent).toBe(BAD);
  expect(target.querySelector('[role="alert"]')?.textContent?.trim()).toBe(
    'What a rendering of this text hides is not known: it could not be checked ' +
      '(RangeError: Invalid <string> length).',
  );
  expect(target.querySelector('.preview .note')?.textContent).toBe(NOTE);
});

it('shows a document as written, without the IDs of its blocks, and says so', () => {
  failWriting(documentParser);
  const block = { id: 'b1', kind: 'paragraph', depth: 0, status: 'kept', math: [] };
  const input = { blocks: [{ ...block, lines: [0, 1] as [number, number] }], macros: NO_MACROS };
  const { html, mismatches, unfinished, waiting } = renderDocument(BAD, input);
  expect(html).toContain('so it is shown as written.</p><pre>This one **fails** at &lt;b&gt;');
  expect(html).not.toContain('data-block');
  expect(mismatches).toEqual([
    {
      lines: [0, 3],
      message: 'the browser could not render it: RangeError: Invalid <string> length',
    },
  ]);
  expect([unfinished, waiting.size]).toEqual([false, 0]);
});
