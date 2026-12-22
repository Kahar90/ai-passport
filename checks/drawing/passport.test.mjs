// What Passport changed in the drawing engine: words that take the place of others, and the takeaway strip.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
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

test('words written in a column of a comparison stay in it', () => {
  const within = (page, words, left, right) => {
    const box = find(page, words).getBBox();
    assert.ok(box.x >= left && box.x + box.width <= right, words + ' ' + JSON.stringify(box));
  };
  const page = run('rect(120, 110, 250, 300); rect(420, 110, 250, 300); text(300, 200, "wound spring", {size: 20, align: "start"});'
    + 'text(240, 260, "a sweeping seconds hand", {size: 20, align: "start"}); text(545, 300, "the crystal shakes 32,768 times a second", {size: 20});');
  within(page, 'wound spring', 120, 370);
  within(page, 'a sweeping seconds hand', 120, 370);
  within(page, 'the crystal shakes 32,768 times a second', 420, 670);
  // A heading across the box's top line, and words between the boxes, stay where they were put.
  const other = run('rect(120, 160, 250, 300); text(245, 160, "a heading wider than its box", {size: 20}); text(390, 200, "or", {size: 20});');
  assert.equal(Number(find(other, 'a heading wider than its box').attributes.y), 160);
  assert.equal(Number(find(other, 'or').attributes.x), 390);
});

test('takeaway without a card still shows', () => {
  const page = openStage();
  page.draw('step(1); say("a"); takeaway("just this");');
  assert.ok(page.runUntil('finished'));
  assert.ok(find(page, 'just this'));
});

// The marks a program sends the page, from the real worker with no page.
const source = readFileSync(new URL('../../bridge/drawing/page/stage-worker.js', import.meta.url), 'utf8');
function changes(...statements) {
  let sent = null;
  const self = { console: { log() {}, warn() {}, error() {} }, postMessage: data => { sent = JSON.parse(JSON.stringify(data)); } };
  self.self = self;
  vm.createContext(self);
  vm.runInContext(source, self);
  self.onmessage({ data: { type: 'begin', w: 1280, h: 720 } });
  const marks = [];
  const START = ['const f = figure(200, 120, 400, 300)', 'const a = f.box({w: 1})', 'const b = f.sphere({r: 1})', 'const s = f.box({w: 0.1, parent: a})'];
  [...START, ...statements].forEach((code, seq) => {
    self.onmessage({ data: { type: 'run', seq, code } });
    assert.equal(sent.error, null);
    marks.push(...sent.marks);
  });
  return marks.filter(m => m.do === 'change3d').map(m => [[].concat(m.part).join(' '), m.params.hidden]);
}

test('only() takes the other parts of a figure away and brings them back', () => {
  assert.deepEqual(changes('f.only(b);'), [['part1 part3', true], ['part2', false]]);
  // A part in another one stays with it, and keeps the one it is in.
  assert.deepEqual(changes('f.only(a);'), [['part2', true], ['part1 part3', false]]);
  assert.deepEqual(changes('f.only([s]);'), [['part2', true], ['part1 part3', false]]);
  assert.deepEqual(changes('f.only();'), [['part1 part2 part3', false]]);
  assert.deepEqual(changes('f.only("nothing");'), []);
});

test('hide and show written without their brackets still work', () => {
  assert.deepEqual(changes("const lid = f.cyl({r: 1, mat: 'ceramic:'}).hide", 'lid.show;'), [['part4', true], ['part4', false]]);
  assert.deepEqual(changes('b.hide();'), [['part2', true]]);
});
