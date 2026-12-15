// SPDX-License-Identifier: MIT
import { describe, expect, it } from 'vitest';
import {
  MAX_RICH_SOURCE,
  equationRefusal,
  equationSource,
  formatSource,
  keepMode,
  readMode,
  richRefusal,
} from './richDraft';

describe('the view a draft opens in', () => {
  it('is Rich at first, then the one chosen last', () => {
    const kept = new Map<string, string>();
    const storage = {
      getItem: (key: string) => kept.get(key) ?? null,
      setItem: (key: string, value: string) => void kept.set(key, value),
    };
    expect(readMode(storage)).toBe('rich');
    keepMode('split', storage);
    expect(readMode(storage)).toBe('split');
  });

  it('is Rich when what was kept is no view, or storage fails', () => {
    expect(readMode({ getItem: () => 'wysiwyg' })).toBe('rich');
    // Preview is gone (owner, 2026-12-15): a view kept from before it reads as Rich.
    expect(readMode({ getItem: () => 'preview' })).toBe('rich');
    expect(
      readMode({
        getItem: () => {
          throw new Error('denied');
        },
      }),
    ).toBe('rich');
    expect(() =>
      keepMode('source', {
        setItem: () => {
          throw new Error('full');
        },
      }),
    ).not.toThrow();
  });
});

describe('when the Rich view does not open', () => {
  it('opens on ordinary drafts, with front matter too', () => {
    expect(richRefusal('')).toBeNull();
    expect(richRefusal('# Title\n\nText with $x$.\n')).toBeNull();
    expect(richRefusal('---\ntitle: T\n---\n\nText.\n')).toBeNull();
    expect(richRefusal('---\n\nA rule, then text.\n')).toBeNull();
  });

  it('refuses a draft that is too long, has carriage returns, or is only front matter', () => {
    expect(richRefusal('a'.repeat(MAX_RICH_SOURCE + 1))).toContain('more than the Rich view edits');
    expect(richRefusal('one\r\ntwo')).toContain('carriage returns');
    expect(richRefusal('---\ntitle: T\n---\n')).toContain('front matter alone');
    expect(richRefusal('---\ntitle: T\n...\n\n')).toContain('front matter alone');
  });
});

describe("the toolbar in the Source view's Markdown", () => {
  it('wraps the selection in marks and keeps it selected', () => {
    expect(formatSource({ value: 'a claim here', start: 2, end: 7 }, 'bold')).toEqual({
      value: 'a **claim** here',
      start: 4,
      end: 9,
    });
    expect(formatSource({ value: 'Lemma', start: 0, end: 5 }, 'italic').value).toBe('*Lemma*');
    expect(formatSource({ value: 'x', start: 0, end: 1 }, 'code').value).toBe('`x`');
  });

  it('marks each selected line, in place of the mark it has', () => {
    const value = 'one\ntwo\nthree';
    expect(formatSource({ value, start: 5, end: 5 }, 'heading').value).toBe('one\n## two\nthree');
    expect(formatSource({ value, start: 5, end: 5 }, 'heading', 3).value).toBe(
      'one\n### two\nthree',
    );
    expect(formatSource({ value, start: 1, end: 9 }, 'bullets').value).toBe(
      '- one\n- two\n- three',
    );
    expect(formatSource({ value, start: 1, end: 9 }, 'numbers').value).toBe(
      '1. one\n2. two\n3. three',
    );
    expect(formatSource({ value: '- one\n## two', start: 0, end: 12 }, 'quote').value).toBe(
      '> one\n> two',
    );
    expect(
      formatSource({ value: '## one\n> two\n3. three', start: 0, end: 21 }, 'paragraph').value,
    ).toBe('one\ntwo\nthree');
  });
});

describe('a formula from the equation form', () => {
  it('is refused when it could not be read back as written', () => {
    expect(equationRefusal('  ')).toContain('Enter the LaTeX');
    expect(equationRefusal('a $ b')).toContain('\\$');
    expect(equationRefusal('a\n\nb')).toContain('blank line');
    expect(equationRefusal('p = \\$3')).toBeNull();
    expect(equationRefusal('\\frac{a}{b}')).toBeNull();
  });

  it('is written between dollars in the Source view, displayed on lines of its own', () => {
    expect(equationSource({ value: 'Let  hold.', start: 4, end: 4 }, ' x+1 ', false)).toEqual({
      value: 'Let $x+1$ hold.',
      start: 9,
      end: 9,
    });
    expect(
      equationSource({ value: 'Before.\nAfter.', start: 7, end: 7 }, 'a = b', true).value,
    ).toBe('Before.\n\n$$\na = b\n$$\n\nAfter.');
    expect(equationSource({ value: '', start: 0, end: 0 }, 'a', true).value).toBe('$$\na\n$$');
    expect(equationSource({ value: 'One.\n\n', start: 6, end: 6 }, 'a', true).value).toBe(
      'One.\n\n$$\na\n$$',
    );
  });
});
