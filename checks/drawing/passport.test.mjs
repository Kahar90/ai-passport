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

test('bars that fill in beat by beat stay one bar per column', () => {
  // Written by Hermes: each bar stood there three times.
  const marks = marksOf(CHART, "g.bars([12, 0, 0], {values: true, colors: ['blue', 'grey', 'grey']})", "g.bars([12, 15, 0], {values: true, colors: ['blue', 'teal', 'grey']})",
    "g.bars([12, 15, 36], {values: true, colors: ['blue', 'teal', 'red']})", "g.bars([12, 15, 36], {values: true, colors: ['green', 'teal', 'red']})");
  const gone = new Set(marks.filter(m => m.hidden).flatMap(m => m.targets)), left = marks.filter(m => !gone.has(m.n));
  assert.deepEqual(barsOf(left).map(m => m.h > 1 && Math.round(m.at[0])), barsOf(marks).slice(0, 3).map(m => Math.round(m.at[0])));
  assert.deepEqual(wordsIn(left), ['12', '15', '36']);
  assert.equal(marks.filter(m => m.moves).length, 0);
  assert.equal(marks.filter(m => m.do === 'change2d').at(-1).color, 'green');
  // One column at a time, and a list that gets longer.
  for (const lines of [['g.bars([12, 0, 0])', 'g.bars([0, 15, 0])', 'g.bars([0, 0, 36])'], ['g.bars([12])', 'g.bars([12, 15])', 'g.bars([12, 15, 36])']]) {
    const all = marksOf(CHART, ...lines), away = new Set(all.filter(m => m.hidden).flatMap(m => m.targets));
    assert.equal(barsOf(all).filter(m => !away.has(m.n)).length, 3, lines[0]);
    assert.equal(all.filter(m => m.moves).length, 0);
  }
  // Two names are two series, whatever the values.
  assert.equal(marksOf(CHART, "g.bars([12, 0, 0], {label: 'a'})", "g.bars([0, 15, 0], {label: 'b'})").filter(m => m.moves).length, 1);
});

test('two named series have one colour each, that of their name', () => {
  const marks = marksOf(CHART, "g.bars([30, 15, 36], {colors: ['blue', 'green', 'orange'], label: 'price', values: true})", "g.bars([3, 4, 5], {colors: ['purple', 'red', 'teal'], label: 'hours'})");
  const now = new Map(barsOf(marks).map(m => [m.n, m.color]));
  for (const m of marks.filter(m => m.do === 'change2d' && m.color)) for (const n of m.targets) if (now.has(n)) now.set(n, m.color);
  assert.deepEqual([...now.values()], ['blue', 'blue', 'blue', 'purple', 'purple', 'purple']);
});

test('everything in an engine keeps time', () => {
  for (const [cylinders, strokes, order, pairs] of [[1, 4, '1', 'none'], [2, 4, '1-2', '1 and 2'], [3, 4, '1-3-2', 'none'], [4, 4, '1-3-4-2', '1 and 4, 2 and 3'],
    [6, 4, '1-5-3-6-2-4', '1 and 6, 2 and 5, 3 and 4'], [1, 2, '1', 'none'], [4, 2, '1-3-4-2', 'none']]) {
    const marks = marksOf(`const e = engine(0, 0, 800, 500, {cylinders: ${cylinders}, strokes: ${strokes}, speed: 20})`, 'text(9, 9, e.order + " / " + e.pairs)');
    assert.equal(marks.at(-1).text, order + ' / ' + pairs);
    const path = id => marks.find(m => m.do === 'motion3d' && m.part === id && m.kind === 'path')?.params;
    const made = (kind, test) => marks.filter(m => m.do === 'part3d' && m.kind === kind && test(m.params)).map(m => m.id);
    const pistons = made('cyl', p => p.r === 0.5 && p.h === 0.75), rods = made('box', p => p.h === 1.7);
    assert.equal(pistons.length, cylinders);
    const turns = strokes / 2, valves = color => made('cyl', p => String(p.mat).includes(color) && p.r2);
    order.split('-').forEach((no, k) => {
      const { frames, period } = path(pistons[no - 1]), n = frames.length, fires = Math.round(k * n / cylinders);
      assert.equal(period, 3 * turns);
      const height = i => frames[((i % n) + n) % n][1], top = Math.max(...frames.map(f => f[1]));
      assert.ok(top - height(fires) < 0.01, `piston ${no} is not at the top when it fires`);
      assert.ok(height(fires + n / turns / 2) - Math.min(...frames.map(f => f[1])) < 0.01); // half a turn on: at the bottom
      // The rod reaches from the pin to the piston all the time, so its middle never leaves the crank's reach.
      for (const [, y, z] of path(rods[no - 1]).frames) assert.ok(Math.abs(z) < 0.26 && y > 0.3 && y < 1.4);
      if (strokes === 4) for (const [color, from] of [['#D64545', 0.25], ['#3B82D6', 0.5]]) {
        const lift = path(valves(color)[no - 1]).frames.map(f => f[1]), shut = Math.max(...lift);
        lift.forEach((v, i) => { const at = (((i - fires) % n) + n) % n / n; if (at < from - 0.01 || at > from + 0.26) assert.ok(shut - v < 0.01, `valve ${color} of ${no} is open at ${at}`); });
        assert.ok(shut - lift[(fires + Math.round((from + 0.125) * n)) % n] > 0.2);
      }
    });
  }
  const marks = marksOf('const e = engine(0, 0, 800, 500, {cylinders: 3})', 'e.only("crank", "pistons")', 'e.part("piston 2").change({color: "red"})', 'e.part("turbo").hide()');
  assert.ok(marks.filter(m => m.do === 'change3d' && m.params.hidden).flatMap(m => m.part).length > 10);
  assert.equal(marks.filter(m => m.do === 'change3d' && m.params.color === 'red').length, 1);
  // Pistons over a crankshaft with nothing between them would float.
  const hidden = new Set(marks.filter(m => m.do === 'change3d' && m.params.hidden).flatMap(m => m.part));
  assert.equal(marks.filter(m => m.do === 'part3d' && m.kind === 'box' && m.params.h === 1.7 && !hidden.has(m.id)).length, 3);
});

test('a name that was never made costs only itself', () => {
  // Written by Hermes: the quiz never came, and a loop over ten parts stopped at the first.
  const marks = marksOf('const f = figure(100, 100, 400, 300)', 'const p1 = f.box({w: 1})', 'const p2 = f.box({w: 1})', 'for (const p of [pin1, p1, p2]) p.hide()',
    'say("Ready?").quiz([{q: "Which?", choices: ["a", "b"], answer: 1, part: pin9}])', 'circle(nowhere + 5, 100, 20)', 'line([[0, 0], [9, 9]])');
  assert.equal(marks.filter(m => m.do === 'change3d').length, 2);
  assert.equal(marks.filter(m => m.do === 'quiz').length, 1);
  assert.equal(marks.filter(m => m.do === 'ellipse').length, 0);
  assert.equal(marks.at(-1).do, 'line');
});

test('a chart label stays by the chart', () => {
  // Written by Hermes: canvas places instead of values, and the words ran off the card.
  for (const line of ["g.label(140, 150, 'sum so far: RM 1,200 + RM 1,500 = RM 2,700', {align: 'start', size: 20})", "g.label(2, 20, 'words that are much too long for this place in the chart')"]) {
    const words = marksOf(CHART, line).find(m => /^(sum|words)/.test(m.text || ''));
    const wide = words.text.length * words.size * 0.42, from = words.align === 'end' ? words.at[0] - wide : words.align === 'start' ? words.at[0] : words.at[0] - wide / 2;
    assert.ok(from >= 95 && from + wide <= 705, JSON.stringify(words));
  }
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

test('words with no free place are written smaller, or take the place of an earlier beat', () => {
  // A column full of lines, and one more line that starts at another place.
  const rows = [125, 150, 175, 200].map((y, i) => `text(130, ${y}, "row ${i} is full of words", {size: 20, align: "start"});`).join(' ');
  const full = 'rect(120, 105, 250, 125); ' + rows, more = 'text(245, 150, "one more line", {size: 20});';
  const page = run(full + 'step(2); say("b"); ' + more);
  assert.deepEqual([0, 1, 2, 3].map(i => gone(page, `row ${i} is full of words`)), [false, true, false, false]);
  assert.equal(Number(find(page, 'one more line').attributes['font-size']), 20);
  // Of one beat both stay.
  const both = run(full + more);
  assert.ok([0, 1, 2, 3].every(i => !gone(both, `row ${i} is full of words`)));
  // A little too wide for the gap: smaller, and nothing goes.
  const tight = run('rect(120, 105, 250, 125); ' + rows.replaceAll('is full of words', 'here') + 'step(2); say("b"); text(290, 150, "fifteen letters", {size: 22});');
  assert.ok([0, 1, 2, 3].every(i => !gone(tight, `row ${i} here`)));
  assert.ok(Number(find(tight, 'fifteen letters').attributes['font-size']) < 22);
});

// A diagram's marks: its boxes, its arrows' straight pieces and its words' boxes.
function diagramOf(options, ...calls) {
  const marks = marksOf('chart(100, 100, 200, 200, {})', `const d = diagram(60, 90, 890, 430, ${options})`, ...calls);
  const from = marks.findIndex(m => m.do === 'rect'), own = marks.slice(from);
  return {
    marks: own, boxes: own.filter(m => m.do === 'rect' && !m.dashed).map(m => ({ x: m.at[0], y: m.at[1], w: m.w, h: m.h })),
    arrows: own.filter(m => m.do === 'arrow'), words: own.filter(m => m.do === 'text'),
  };
}
const crosses = ([ax, ay], [bx, by], b) => Math.max(ax, bx) > b.x + 1 && Math.min(ax, bx) < b.x + b.w - 1 && Math.max(ay, by) > b.y + 1 && Math.min(ay, by) < b.y + b.h - 1;

test('a diagram\'s arrows go round its boxes, from one to the other', () => {
  const ids = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i'];
  const rows = "{rows: [['a: Browser', 'b: Load balancer', 'c: Web server'], ['d: Cache', 'e: Queue', 'f: Worker'], ['g: Database', 'h: Files', 'i: Mail service']]}";
  for (const from of ids) for (const to of ids) {
    if (from === to) continue;
    const { boxes, arrows } = diagramOf(rows, `d.arrow('${from}', '${to}', 'sends')`);
    assert.equal(boxes.length, 9);
    const pts = arrows[0].pts, name = from + ' to ' + to;
    for (let i = 1; i < pts.length; i++) {
      assert.ok(Math.abs(pts[i][0] - pts[i - 1][0]) < 2.5 || Math.abs(pts[i][1] - pts[i - 1][1]) < 2.5, name + ' is not straight: ' + JSON.stringify(pts));
      for (const box of boxes) assert.ok(!crosses(pts[i - 1], pts[i], box), name + ' goes through a box: ' + JSON.stringify(pts));
    }
    const touches = (p, b) => p[0] >= b.x - 5 && p[0] <= b.x + b.w + 5 && p[1] >= b.y - 5 && p[1] <= b.y + b.h + 5;
    assert.ok(touches(pts[0], boxes[ids.indexOf(from)]) && touches(pts.at(-1), boxes[ids.indexOf(to)]), name);
  }
});

test('arrows between the same boxes stay apart, and notes take each other\'s place', () => {
  const { arrows, marks } = diagramOf("{rows: [['cpu: Processor', 'ram: Memory']]}", "d.arrow('cpu', 'ram', 'address')", "d.arrow('ram', 'cpu', 'data')", "d.arrow('Processor', 'memory', 'again')", "d.note('ram', '15')", "d.note('ram', '16')");
  const heights = arrows.map(m => Math.round(m.pts[0][1] / 4));
  assert.equal(new Set(heights).size, 3, JSON.stringify(heights));
  const first = marks.find(m => m.text === '15');
  assert.ok(marks.some(m => m.do === 'change2d' && m.target === first.n && m.hidden));
});

test('a diagram forgives short rows, plain names, odd ids and boxes that are not there', () => {
  const { boxes, words } = diagramOf("{rows: [['Start'], ['Is it raining?', {title: 'Take an umbrella', color: 'red'}], 'Go out']}", "d.arrow('Start', 'is it raining')", "d.arrow('start', 'nowhere')", "d.mark('Go out')", "d.clear()", "d.arrow('Take an umbrella', 'Go out', {label: 'then'})");
  assert.equal(boxes.length, 4);
  assert.ok(words.some(m => m.text === 'then'));
});

test('no other words stay in the takeaway strip', () => {
  const page = run('text(180, 516, "clean blood back", {size: 20}); step(2); say("b"); takeaway("filter, waste out");');
  assert.ok(gone(page, 'clean blood back') && !gone(page, 'filter, waste out'));
  // Words that were pushed down there on their way, too.
  const pushed = run('text(180, 480, "clean blood"); text(180, 482, "clean blood back"); step(2); say("b"); takeaway("filter, waste out");');
  for (const words of ['clean blood', 'clean blood back']) assert.ok(gone(pushed, words) || find(pushed, words).getBBox().y + 20 < 500, words);
});

test('a column of a diagram that nobody is in takes no room', () => {
  const wide = diagramOf("{rows: [['a: One', 'b: Two'], [null, 'c: Three']]}").boxes, other = diagramOf("{rows: [['a: One', 'b: Two', null], [null, 'c: Three', null]]}").boxes;
  assert.deepEqual(other, wide);
});

test('several names declared at once are kept', () => {
  run('const a = {x: 120}; const b = {x: 300}; text(a.x, 200, "left"); text(b.x, 200, "right");');
  run('const [left, top = 5] = [120, 130]; const {x: far, y} = {x: 400, y: 300}; const [first, ...others] = range(4); text(left, top + 60, "one"); text(far, y, "two"); text(others[2] * 100 + 100, 400, "three");');
});

test('stacked parts touch', () => {
  const parts = marksOf('chart(100, 100, 200, 200, {})', 'const f = figure(200, 120, 400, 300)', "const [base, ball, tip] = f.stack([['cyl', {r: 1, h: 2}], ['sphere', {r: 0.5}], {kind: 'cone', r: 0.5, h: 1}], {at: [1, -3, 0]})", "tip.label('tip')", "f.stack([['box', {w: 2, h: 1}], ['cyl', {r: 1, h: 4}]], {axis: 'x'})").filter(m => m.do === 'part3d');
  assert.deepEqual(parts.map(m => m.params.at), [[1, -2, 0], [1, -0.5, 0], [1, 0.5, 0], [1, 0, 0], [4, 0, 0]]);
});

test('charts and timelines keep out of the takeaway strip', () => {
  const page = run("const t = timeline(120, 530, 560, {from: 1, to: 9, step: 1}); t.event(4, 'landing', {side: 'below'}); t.event(7, 'home', {side: 'below'}); takeaway('there and back');");
  const strip = find(page, 'there and back');
  assert.ok(!gone(page, 'there and back') && !gone(page, 'landing'));
  for (const words of ['landing', 'home', '5']) assert.ok(find(page, words).getBBox().y + 10 < 490, words);
  assert.ok(Number(strip.attributes.y) > 490);
});
