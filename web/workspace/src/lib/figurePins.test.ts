// SPDX-License-Identifier: MIT
import { describe, expect, it } from 'vitest';
import { chartOf, imagePin, type Pin } from './figureRefs';

const sha = (digit: string) => digit.repeat(64);
const pins: Pin[] = [
  {
    kind: 'image',
    path: 'plots/t.svg',
    artifact: 'art-1',
    revision: 2,
    sha256: sha('a'),
    media_type: 'image/svg+xml',
  },
  {
    kind: 'chart_data',
    path: 'data/a.csv',
    artifact: 'art-2',
    revision: 1,
    sha256: sha('b'),
    block: 'b4',
  },
  {
    kind: 'image',
    path: 'plots/t.svg',
    artifact: 'art-1',
    revision: 3,
    sha256: sha('c'),
    media_type: 'image/svg+xml',
  },
  {
    kind: 'chart_data',
    path: 'data/a.csv',
    artifact: 'art-2',
    revision: 4,
    sha256: sha('d'),
    block: 'b7',
  },
  { kind: 'image', path: 'plots/gone.png', unresolved: 'deleted' },
];
const chart = (path: string) => JSON.stringify({ data: { url: path }, mark: 'bar' });

describe('the pins a view of single images and charts takes', () => {
  it('gives each image of a path its own pin, in order', () => {
    expect(imagePin(pins, 'plots/t.svg', 0)?.revision).toBe(2);
    expect(imagePin(pins, 'plots/t.svg', 1)?.revision).toBe(3);
    expect(imagePin(pins, 'plots/t.svg', 2)).toBeNull();
    expect(imagePin(pins, 'plots/gone.png', 0)?.unresolved).toBe('deleted');
    // A chart's data is no image, and a path nothing pins has none.
    expect(imagePin(pins, 'data/a.csv', 0)).toBeNull();
    expect(imagePin(pins, 'https://example.org/a.png', 0)).toBeNull();
  });

  it('gives a chart the pins of its data paths, after those the charts before it took', () => {
    const first = chartOf(pins, chart('data/a.csv'), []);
    expect(first.data.map((item) => item.revision)).toEqual([1]);
    expect(first.broken).toEqual([]);
    expect(first.check).toBeNull();
    const second = chartOf(pins, chart('data/a.csv'), [chart('data/a.csv')]);
    expect(second.data.map((item) => item.revision)).toEqual([4]);
    const third = chartOf(pins, chart('data/a.csv'), [chart('data/a.csv'), chart('data/a.csv')]);
    expect(third.data).toEqual([]);
    expect(third.broken.map((item) => item.path)).toEqual(['data/a.csv']);
  });

  it('draws at once only the first charts of a text', () => {
    expect(chartOf(pins, chart('data/a.csv'), []).drawn).toBe(true);
    expect(
      chartOf(
        pins,
        chart('data/x.csv'),
        Array.from({ length: 20 }, () => '{}'),
      ).drawn,
    ).toBe(false);
  });
});
