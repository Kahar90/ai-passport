// What Passport changed in the drawing engine: words that take the place of others, and the takeaway strip.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openStage } from './page-harness.mjs';

const CARD = "step(1); say(\"a\"); const c = {x: 100, y: 50, w: 600, h: 500}; card(c.x, c.y, c.w, c.h, {title: 'T'});\n";
const wordsOf = page => page.made.filter(node => node.tagName === 'text' && !node.attributes.visibility && node.parentNode);
const find = (page, words) => wordsOf(page).find(node => node.textContent === words);
// Hidden words fade to nothing in their group.
const gone = (page, words) => page.animations.some(a => a.keyframes.at(-1)?.opacity === 0 && (a.node === find(page, words)?.parentNode || a.node === find(page, words)));
const run = program => {
  const page = openStage();
  page.draw(CARD + program);
  assert.ok(page.runUntil('finished'));
  assert.deepEqual(page.sent.filter(m => m.type === 'error'), []);
  return page;
};

test('words at the place of an earlier beat take that place', () => {
  const page = run('text(400, 300, "old words"); step(2); say("b"); text(400, 300, "new words");');
  assert.ok(gone(page, 'old words'));
  assert.ok(!gone(page, 'new words'));
  assert.equal(Number(find(page, 'new words').attributes.y), 300);
});

test('words of one beat are kept apart, not replaced', () => {
  const page = run('text(400, 300, "one"); text(400, 300, "two");');
  assert.ok(!gone(page, 'one'));
  assert.notEqual(Number(find(page, 'two').attributes.y), 300);
});

test('the takeaway fits its strip and clears what was there', () => {
  const words = 'a very long line to remember that would never fit across the card at its full size of twenty four';
  const page = run(`text(400, 515, "low words"); step(2); say("b"); takeaway(${JSON.stringify(words)});`);
  assert.ok(gone(page, 'low words'));
  const box = find(page, words).getBBox();
  assert.ok(box.y >= 494 && box.y + box.height <= 534, JSON.stringify(box));
  assert.ok(box.x >= 100 && box.x + box.width <= 700, JSON.stringify(box));
});

test('a moved label stays out of the strip', () => {
  const page = run('text(400, 470, "first"); text(400, 470, "second");');
  const box = find(page, 'second').getBBox();
  assert.ok(box.y + box.height <= 490, JSON.stringify(box));
});

test('takeaway without a card still shows', () => {
  const page = openStage();
  page.draw('step(1); say("a"); takeaway("just this");');
  assert.ok(page.runUntil('finished'));
  assert.ok(find(page, 'just this'));
});
