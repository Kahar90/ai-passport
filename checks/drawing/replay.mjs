// Runs drawing programs in the pretend page, in seconds, and lists their errors and the words that overlap or leave the
// canvas:  node checks/drawing/replay.mjs programs.json [name]
// programs.json is {name: [[id, program], [id, follow-up], …]}. Letters are measured roughly, so look at a real picture
// before you believe a small overlap. Words turned on their side and words under a newer card are listed wrongly.
import { openStage } from './page-harness.mjs';
import { readFileSync } from 'node:fs';
const only = process.argv[3];
for (const [s, turns] of Object.entries(JSON.parse(readFileSync(process.argv[2])))) {
  if (only && !s.endsWith(only)) continue;
  const page = openStage(); let n = 0;
  for (const [i, code] of turns) {
    page.sent.length = 0; let ok = false;
    page.handle(n++ ? {type:'continueStream',pace:'estimate'} : {type:'beginStream',w:1280,h:720});
    page.handle({type:'feed',code,done:true}); ok = page.runUntil('finished', 300);
    const err = page.sent.filter(m => m.type === 'error').map(m => m.text);
    const hidden = new Set(); for (const a of page.animations) { const o = a.keyframes.at(-1)?.opacity; if (o === undefined) continue; if (o === 0) hidden.add(a.node); else hidden.delete(a.node); }
    const vis = node => { for (let k = node; k; k = k.parentNode) { if (hidden.has(k) || k.attributes?.visibility === 'hidden' || k.attributes?.opacity === '0') return false; if (!k.parentNode && k.tagName !== 'svg') return false; } return true; };
    const words = page.made.filter(m => m.tagName === 'text' && m.textContent && vis(m)).map(m => ({ t: m.textContent, b: m.getBBox() }));
    const bad = [];
    for (let a = 0; a < words.length; a++) { const p = words[a].b;
      if (p.x < 0 || p.y < 0 || p.x + p.width > 1280 || p.y + p.height > 720) bad.push('OFF ' + words[a].t + ' ' + Object.values(p).map(Math.round));
      for (let c = a + 1; c < words.length; c++) { const q = words[c].b;
        const w = Math.min(p.x + p.width, q.x + q.width) - Math.max(p.x, q.x), h = Math.min(p.y + p.height, q.y + q.height) - Math.max(p.y, q.y);
        if (w > 6 && h > 5) bad.push(`HIT "${words[a].t}" / "${words[c].t}" ${Math.round(w)}x${Math.round(h)}`); } }
    console.log(s.slice(-6), i, 'fin', ok && Math.round(ok.at), 'words', words.length, err, bad.slice(0, 6));
  }
}
