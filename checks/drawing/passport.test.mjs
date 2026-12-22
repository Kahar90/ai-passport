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

test('a numbered list in a box stays in line', () => {
  const page = run('rect(300, 140, 285, 330);'
    + [1, 2, 3].map(n => `circle(338, ${160 + 60 * n}, 16); text(338, ${160 + 60 * n}, "${n}", {size: 24}); text(368, ${160 + 60 * n}, "${n} tooth pushes the pallet wheel", {size: 19, align: "start"});`).join(''));
  for (const n of [1, 2, 3]) {
    const line = find(page, n + ' tooth pushes the pallet wheel'), box = line.getBBox();
    assert.deepEqual([Number(line.attributes.x), Number(line.attributes.y), Number(find(page, String(n)).attributes.y)], [368, 160 + 60 * n, 160 + 60 * n]);
    assert.ok(box.x + box.width <= 585, JSON.stringify(box));
  }
});

test('a bob far bigger than the part is a swing in degrees', () => {
  const motions = marksOf('chart(100, 100, 200, 200, {})', 'const f = figure(200, 120, 400, 300)', "const wheel = f.torus({r: 0.5}).bob({axis: 'z', amount: 18, period: 1})",
    "f.box({w: 1}).bob({axis: 'y', amount: 0.3})", "f.box({w: 0.1, h: 2}).swing({axis: 'z', angle: 12})").filter(m => m.do === 'motion3d');
  assert.deepEqual(motions.map(m => [m.kind, m.params.axis, m.params.angle]), [['swing', 'y', 18], ['bob', 'y', undefined], ['swing', 'z', 12]]);
});

test('a part of another part may be placed by the whole figure', () => {
  const places = marksOf('chart(100, 100, 200, 200, {})', 'const f = figure(200, 120, 400, 300)', 'const wheel = f.torus({r: 0.55, at: [0, 0.26, -2.3]})',
    'f.box({w: 1, at: [0, 0.26, -2.3], parent: wheel})', 'f.cyl({r: 0.05, at: [0, 0.26, -1.8], parent: wheel})', 'f.cyl({r: 0.05, at: [0.5, 0, 0], parent: wheel})',
    'const post = f.cyl({r: 0.2, at: [0.1, 0.4, 0]})', 'f.box({w: 0.7, at: [0.4, 0.7, 0], parent: post})').filter(m => m.do === 'part3d').map(m => m.params.at.map(v => Math.round(v * 100) / 100 + 0));
  assert.deepEqual(places, [[0, 0.26, -2.3], [0, 0, 0], [0, 0, 0.5], [0.5, 0, 0], [0.1, 0.4, 0], [0.4, 0.7, 0]]);
});

test('takeaway without a card still shows', () => {
  const page = openStage();
  page.draw('step(1); say("a"); takeaway("just this");');
  assert.ok(page.runUntil('finished'));
  assert.ok(find(page, 'just this'));
});

// The marks a program sends the page, from the real worker with no page.
const source = readFileSync(new URL('../../bridge/drawing/page/stage-worker.js', import.meta.url), 'utf8');
function marksOf(...statements) {
  let sent = null;
  const self = { console: { log() {}, warn() {}, error() {} }, postMessage: data => { sent = JSON.parse(JSON.stringify(data)); } };
  self.self = self;
  vm.createContext(self);
  vm.runInContext(source, self);
  self.onmessage({ data: { type: 'begin', w: 1280, h: 720 } });
  const marks = [];
  const START = statements[0].includes('chart(') ? [] : ['const f = figure(200, 120, 400, 300)', 'const a = f.box({w: 1})', 'const b = f.sphere({r: 1})', 'const s = f.box({w: 0.1, parent: a})'];
  [...START, ...statements].forEach((code, seq) => {
    self.onmessage({ data: { type: 'run', seq, code } });
    assert.equal(sent.error, null);
    marks.push(...sent.marks);
  });
  return marks;
}
const changes = (...statements) => marksOf(...statements).filter(m => m.do === 'change3d').map(m => [[].concat(m.part).join(' '), m.params.hidden]);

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

const CHART = "const g = chart(100, 100, 600, 300, {x: {labels: ['a', 'b', 'c']}, y: {from: 0, to: 40}})";
const barsOf = marks => marks.filter(m => m.do === 'rect');
const wordsIn = marks => marks.filter(m => m.do === 'text' && m.size === 20).map(m => m.text);

test('the same bars in other colours are the bars that are up, recoloured', () => {
  const marks = marksOf(CHART, "g.bars([10, 30, 20], {values: true})", "g.bars([10, 30, 20], {values: true, colors: ['blue', 'red', 'blue']})");
  assert.equal(barsOf(marks).length, 3);
  assert.deepEqual(wordsIn(marks), ['10', '30', '20']);
  const change = marks.filter(m => m.do === 'change2d');
  assert.equal(change.length, 1);
  assert.equal(change[0].color, 'red');
  assert.deepEqual(change[0].targets, [barsOf(marks)[1].n, barsOf(marks)[1].n + 1]);
  // Numbers asked for later are written then, once.
  assert.deepEqual(wordsIn(marksOf(CHART, 'g.bars([10, 30, 20])', 'g.bars([10, 30, 20], {values: true})', 'g.bars([10, 30, 20], {values: true})')), ['10', '30', '20']);
});

test('other values over the same columns stand beside the first', () => {
  const marks = marksOf(CHART, "g.bars([10, 30, 20], {values: true, label: 'sales'})", "g.bars([5, 15, 10], {color: 'red', label: 'costs'})", "g.bars([1, 2, 3], {color: 'teal'})");
  const now = new Map(barsOf(marks).map(m => [m.n, { x: m.at[0], w: m.w }]));
  const drawnAt = new Map(barsOf(marks).map(m => [m.n, m]));
  for (const change of marks.filter(m => m.moves)) for (const move of change.moves) {
    const bar = drawnAt.get(move.target);
    if (!bar) continue;
    const w = bar.w * move.narrower;
    now.set(move.target, { x: move.home + move.dx - w / 2, w });
  }
  const spans = [...now.values()].sort((a, b) => a.x - b.x);
  assert.equal(spans.length, 9);
  for (let i = 1; i < spans.length; i++) assert.ok(spans[i].x >= spans[i - 1].x + spans[i - 1].w - 0.01, JSON.stringify(spans));
  const names = marks.filter(m => m.text === 'sales' || m.text === 'costs');
  assert.deepEqual(names.map(m => m.color), ['blue', 'red']);
  assert.ok(names[1].at[0] > names[0].at[0] + 40);
});

test('moved and recoloured bars play on the page', () => {
  const page = run("const g = chart(120, 120, 560, 340, {x: {labels: ['a', 'b']}, y: {from: 0, to: 40}}); g.bars([10, 30], {values: true}); step(2); say('b');"
    + "g.bars([10, 30], {colors: ['blue', 'red']}); g.bars([20, 5], {color: 'teal', values: true});");
  assert.deepEqual(page.sent.filter(m => m.type === 'log' && /no mark/.test(m.text)), []);
  assert.ok(page.animations.some(a => /scale\(0\.\d+, 1\)/.test(a.keyframes.at(-1)?.transform || '')));
});

test('a comment after a statement never costs a name', () => {
  // Written by Hermes: without `f` the whole 3D watch was missing.
  const marks = marksOf('chart(100, 100, 200, 200, {})',
    "const f = figure(200, 120, 400, 300, {tilt: 56})\n// Case: round steel body, dial removed. It's flat: y is up.",
    "const rim = f.torus({r: 1}) // the rim, on top\n/* and more, here */", "const a = 1, // one, two\n  b = 'x, // y'", "f.box({w: a, name: b})",
    "rim.hide // away, for now");
  assert.equal(marks.filter(m => m.do === 'part3d').length, 2);
  assert.equal(marks.filter(m => m.do === 'part3d')[1].params.name, 'x, // y');
  assert.deepEqual(marks.filter(m => m.do === 'change3d').map(m => m.params.hidden), [true]);
});
