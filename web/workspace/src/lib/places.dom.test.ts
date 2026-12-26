// SPDX-License-Identifier: MIT
// Back and Forward bring a page back to where it was left (places.ts), here a list of items
// of 100 pixels in a box of 400.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Places } from './places';
import { followLink, layOut } from './placesTesting';

let box: HTMLElement;
let places: Places;
const ends: (() => void)[] = [];

beforeEach(() => {
  vi.useFakeTimers({
    toFake: ['Date', 'performance', 'requestAnimationFrame', 'cancelAnimationFrame'],
  });
  sessionStorage.clear();
  history.replaceState(null, '', '#/list');
  document.body.innerHTML = '<main id="workspace-content"></main>';
  box = document.querySelector('main')!;
  layOut(box);
  open();
});
afterEach(() => {
  for (const end of ends.splice(0)) end();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** The app as it is loaded, some time after it was before. A page is empty until the test
 * gives it its content, and the box is at its top then. */
function open(): void {
  vi.advanceTimersByTime(1000);
  places = new Places();
  ends.push(
    places.follow(() => {
      box.replaceChildren();
      expect(box.scrollTop).toBe(0);
    }),
  );
}
/** The page's content: a list of so many items, with the attributes a test gives them. */
function load(items = 20, more: (name: number) => string = () => ''): void {
  const list = Array.from({ length: items }, (_, name) => `<li id="i${name}" ${more(name)}></li>`);
  box.innerHTML = `<ol>${list.join('')}</ol>`;
}
const frame = () => vi.advanceTimersToNextFrame();
/** How far down its box an item begins. */
const at = (name: number) => document.getElementById(`i${name}`)!.getBoundingClientRect().top - 50;
/** The list, scrolled so that item 5 begins 50 pixels down, left by a link. */
function leave(): void {
  load();
  box.scrollTop = 450;
  followLink('#/entry');
}

describe('Back', () => {
  it('brings a page back to the item it was left at, once that is there', () => {
    leave();
    expect(box.scrollTop).toBe(0);
    history.back();
    frame();
    // The first of it, then all, with more above the item than there was.
    load(3);
    frame();
    expect(box.scrollTop).toBe(0);
    load(20, (name) => (name === 1 ? 'data-tall="300"' : ''));
    frame();
    expect(at(5)).toBe(50);
    expect(box.scrollTop).toBe(650);
    // A picture above takes its height, an item comes before all, then the page is read again.
    document.getElementById('i2')!.setAttribute('data-tall', '500');
    frame();
    expect(at(5)).toBe(50);
    box.firstElementChild!.prepend(document.createElement('li'));
    frame();
    expect(at(5)).toBe(50);
    load();
    frame();
    expect(at(5)).toBe(50);
  });

  it('finds the item once what comes before it is there too', () => {
    leave();
    history.back();
    load();
    const first = [...box.querySelectorAll('li')].slice(0, 3);
    for (const item of first) item.remove();
    frame();
    box.firstElementChild!.prepend(...first);
    frame();
    expect(at(5)).toBe(50);
  });

  it('needs no more than the first item that began on screen, not what it held', () => {
    load();
    document.getElementById('i5')!.innerHTML = '<p></p><p></p>';
    box.scrollTop = 450;
    followLink('#/entry');
    history.back();
    load(20, (name) => (name === 1 ? 'data-tall="300"' : ''));
    frame();
    expect(at(5)).toBe(50);
  });

  it('goes as far down as the page was when the item is there no more', () => {
    leave();
    history.back();
    box.innerHTML = '<p data-tall="800"></p>';
    frame();
    expect(box.scrollTop).toBe(0);
    box.innerHTML = '<p data-tall="2000"></p>';
    frame();
    expect(box.scrollTop).toBe(450);
  });

  it('and Forward bring back each entry to its own place', () => {
    leave();
    load(30);
    box.scrollTop = 1250;
    history.back();
    load();
    frame();
    expect(box.scrollTop).toBe(450);
    history.forward();
    load(30);
    frame();
    expect(box.scrollTop).toBe(1250);
  });

  it('keeps the place of a page left again before it was read', () => {
    leave();
    load();
    box.scrollTop = 1050;
    followLink('#/evidence');
    // Two presses of Back, then Forward and Back once more, nothing read in between.
    history.back();
    history.back();
    history.forward();
    load();
    frame();
    expect(box.scrollTop).toBe(1050);
    history.back();
    load();
    frame();
    expect(box.scrollTop).toBe(450);
  });

  it('comes back to the top of a page left there', () => {
    load();
    followLink('#/entry');
    history.back();
    load();
    // As a link's target scrolls into view when it is read.
    box.scrollTop = 300;
    frame();
    expect(box.scrollTop).toBe(0);
  });

  it('has the place after the app is loaded again', () => {
    leave();
    ends.pop()!();
    open();
    history.back();
    load();
    frame();
    expect(box.scrollTop).toBe(450);
  });

  it('works without storage', () => {
    const refused = () => {
      throw new DOMException('refused', 'SecurityError');
    };
    vi.stubGlobal('sessionStorage', { getItem: refused, setItem: refused });
    ends.pop()!();
    open();
    leave();
    expect(box.scrollTop).toBe(0);
    history.back();
    load();
    frame();
    expect(box.scrollTop).toBe(450);
  });

  it('knows the fifty pages left last', () => {
    const visit = (pages: number) => {
      for (let page = 1; page <= pages; page++) followLink(`#/pages/${page}`);
    };
    /** Where the list is after going back past as many. */
    const list = (pages: number) => {
      history.go(-pages);
      load();
      frame();
      return box.scrollTop;
    };
    leave();
    visit(30);
    expect(list(31)).toBe(450);
    visit(30);
    const kept = JSON.parse(sessionStorage.getItem('sandbox-science:places:1')!) as unknown[];
    expect(kept).toHaveLength(50);
    expect(list(30)).toBe(450);
    visit(60);
    expect(list(60)).toBe(0);
  });
});

describe('a link', () => {
  it('opens a page at its top, though it was left further down before', () => {
    leave();
    followLink('#/list');
    expect(places.kept('chat')).toBeNull();
    load();
    frame();
    expect(box.scrollTop).toBe(0);
    expect(places.holds(box.firstElementChild!)).toBe(false);
  });

  it('leaves what others keep in an entry where it is', () => {
    ends.pop()!();
    history.replaceState({ theirs: 1 }, '');
    open();
    leave();
    history.back();
    expect(history.state).toMatchObject({ theirs: 1 });
    load();
    frame();
    expect(box.scrollTop).toBe(450);
  });

  it('to the page on screen, for which Firefox drops the entry’s state, loses no place', () => {
    history.replaceState(null, '');
    window.dispatchEvent(new PopStateEvent('popstate', { state: null }));
    leave();
    history.back();
    load();
    frame();
    expect(box.scrollTop).toBe(450);
  });
});

describe('a page on its way back', () => {
  const wheel = (deltaY: number, deltaX = 0) => new WheelEvent('wheel', { deltaY, deltaX });
  const key = (name: string, more: KeyboardEventInit = {}) =>
    new KeyboardEvent('keydown', { key: name, ...more });
  const press = (button: number) => new PointerEvent('pointerdown', { button });

  /** Where it is once all of it is read, if a reader does this when some of it is. */
  function after(does: Event | (() => void), first = 5): number {
    leave();
    history.back();
    if (first > 0) load(first);
    frame();
    if (does instanceof Event) window.dispatchEvent(does);
    else does();
    frame();
    load();
    frame();
    return box.scrollTop;
  }

  it.each([
    ['turns the wheel', wheel(-40)],
    ['presses a key', key('ArrowDown')],
    ['types', key('a', { shiftKey: true })],
    ['presses or touches something', press(0)],
  ])('stays where it is once the reader %s', (_, does) => {
    expect(after(does)).toBe(0);
  });

  it.each([
    ['the key that went back is held', key('ArrowLeft', { altKey: true })],
    ['the mouse’s own Back button is pressed', press(3)],
    ['a swipe to go back runs out', wheel(2, -60)],
  ])('goes on while %s', (_, does) => {
    expect(after(does)).toBe(450);
  });

  it('goes on after a wheel over a page that is still empty', () => {
    expect(after(wheel(-40), 0)).toBe(450);
  });

  it('holds its own item, and not what the browser’s scroll anchoring would', () => {
    /** A row comes into a list beside the page's items, for the browser to go along with. */
    const row = () => {
      if (box.style.getPropertyValue('overflow-anchor') !== 'none') box.scrollTop += 85;
      frame();
    };
    leave();
    history.back();
    load();
    frame();
    row();
    expect(box.scrollTop).toBe(450);
    window.dispatchEvent(press(0));
    row();
    expect(box.scrollTop).toBe(535);
  });

  it('is left alone once it is scrolled in any other way', () => {
    leave();
    history.back();
    load();
    frame();
    // By its scroll bar, or by a search for a word.
    box.scrollTop = 900;
    frame();
    document.getElementById('i1')!.setAttribute('data-tall', '300');
    frame();
    expect(box.scrollTop).toBe(900);
    expect(box.style.getPropertyValue('overflow-anchor')).toBe('');
  });

  it('is waited for some seconds only', () => {
    leave();
    history.back();
    vi.advanceTimersByTime(9_000);
    load(5);
    frame();
    expect(places.holds(box.firstElementChild!)).toBe(true);
    vi.advanceTimersByTime(2_000);
    expect(places.holds(box.firstElementChild!)).toBe(false);
    load();
    frame();
    expect(box.scrollTop).toBe(0);
  });

  it('is said to be, for what a link would scroll to', () => {
    leave();
    history.back();
    load();
    const item = document.getElementById('i9')!;
    expect(places.holds(item)).toBe(true);
    expect(places.holds(document.body)).toBe(false);
    window.dispatchEvent(press(0));
    expect(places.holds(item)).toBe(false);
  });
});

it('a page left with nothing to scroll in it is not on its way back', () => {
  followLink('#/entry');
  history.back();
  load();
  expect(places.holds(box.firstElementChild!)).toBe(false);
});

describe('what a view keeps', () => {
  it('is given to it on Back, and is still known if it never came to read it', () => {
    const end = places.keep('chat', () => ({ from: 'r08' }));
    followLink('#/entry');
    end();
    expect(places.kept('chat')).toBeNull();
    history.back();
    expect(places.kept('chat')).toEqual({ from: 'r08' });
    followLink('#/evidence');
    history.back();
    expect(places.kept('chat')).toEqual({ from: 'r08' });
    // Loaded again, a page opens as it does from a link.
    ends.pop()!();
    open();
    expect(places.kept('chat')).toBeNull();
  });

  it('is not ended by the one that had the name before it', () => {
    const end = places.keep('pane', () => 'plan');
    places.keep('pane', () => 'agents');
    end();
    followLink('#/entry');
    history.back();
    expect(places.kept('pane')).toBe('agents');
  });
});
