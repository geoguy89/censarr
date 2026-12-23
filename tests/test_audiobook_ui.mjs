// Offline regression for the actual browser-side controller; no browser or media server.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../web/app.js', import.meta.url), 'utf8');
const controller = source.slice(source.indexOf('/* Audiobooks: grouped catalog'));
function fixture(items = []) {
  const elements = new Map();
  const element = sel => {
    if (!elements.has(sel)) elements.set(sel, {
      value: sel === '#book-filter' ? 'all' : '', textContent: '', innerHTML: '',
      disabled: false, addEventListener() {}, setAttribute() {}, open: true
    });
    return elements.get(sel);
  };
  const calls = [];
  const context = vm.createContext({
    $: element, $$: () => [], esc: v => String(v ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
    plural: (n, one, many=one+'s') => n+' '+(n===1?one:many),
    size: n => n ? n+' bytes' : '', state: {view:'queue'}, poll(){},
    toast(){}, setBusy(){}, ask: async ()=>'yes',
    api: async (path,opts) => { calls.push({path,opts}); return {queued:2,skipped:0}; },
    fixtureItems: items, document: {}, empty: () => 'nothing', loading: () => '',
    localStorage: { getItem: () => 'list', setItem() {} },
  });
  vm.runInContext(controller, context);
  vm.runInContext('bookItems = fixtureItems; bookReady=true; renderBooks();', context);
  return {context, elements, calls, run: code => vm.runInContext(code, context)};
}
function row(id,name,group='one',extra={}) {
  return {id, name, group, title:'Book <script>', path:'/audiobooks/'+name, size:1,
    actions:['scan','clean'], status:'unscanned', selection_token:id.repeat(64), ...extra};
}
test('groups multipart files, naturally sorts, escapes metadata and hides unsafe actions', () => {
  const f = fixture([row('a','Part 10'),row('b','Part 2'),row('c','Unavailable','two',{actions:[],status:'missing'})]);
  const html = f.elements.get('#book-list').innerHTML;
  assert.equal((html.match(/class="book-group"/g)||[]).length,2);
  assert.ok(html.indexOf('Part 2') < html.indexOf('Part 10'));
  assert.ok(html.includes('Book &lt;script&gt;'));
  assert.ok(!html.includes('data-book-id="c"'));
  assert.equal(f.elements.get('#book-count').textContent,'2 books · 3 files');
});
test('bulk action uses exactly the displayed eligible revision tokens', async () => {
  const f = fixture([row('a','Part 10'),row('b','Part 2'),row('c','Censored','two',{actions:['restore']})]);
  assert.equal(await f.run("queueBooks('clean',[],true)"),true);
  const {body} = f.calls[0].opts;
  assert.deepEqual(JSON.parse(JSON.stringify(body.selection)),{a:'a'.repeat(64),b:'b'.repeat(64)});
  assert.equal(body.confirm,'MODIFY AUDIOBOOKS');
  assert.equal(body.ids.length,2);
});
test('loading and failed discovery disable queue actions', async () => {
  const f=fixture([row('a','Part 1')]);
  f.run('bookLoading=true;bookControls()');
  assert.equal(f.elements.get('#book-clean-all').disabled,true);
  assert.equal(await f.run("queueBooks('clean',['a'])"),false);
  f.run('bookLoading=false;bookReady=false;bookControls()');
  assert.equal(f.elements.get('#book-scan-all').disabled,true);
  assert.equal(f.calls.length,0);
});
