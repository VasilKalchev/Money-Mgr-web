// Runs a page's scripts in Node with just enough of a browser to call their
// functions (see run_page() in test_frontend.py). Reads {scripts, elements,
// answers, test} as JSON on stdin: the scripts' sources, {selector:
// properties} of elements they look up, {path: JSON} the server answers GETs
// with, and the body of an async function to run after them in the same
// scope. Prints what it returns as JSON. Every write the page sends is added
// to `sent` ({url, method, body}) and answered once `answerWrites` settles.
const vm = require('vm');
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));

function element(props = {}) {
  const none = () => null;
  return {
    value: '', textContent: '', innerHTML: '', hidden: false, style: {}, dataset: {}, children: [], options: [],
    classList: { add: none, remove: none, toggle: none, contains: () => false },
    addEventListener: none, setAttribute: none, getAttribute: none, append: none, appendChild: none, focus: none,
    closest: none, querySelector: () => element(), querySelectorAll: () => [], ...props,
  };
}

const elements = {};
const find = selector => (elements[selector] ??= element(input.elements[selector]));
const alerts = [];
const sent = [];
const tick = () => new Promise(resolve => { setImmediate(resolve); });
async function fetchStub(url, init = {}) {
  let answer = { ok: true };
  if ((init.method || 'GET') === 'GET') {
    answer = input.answers[url.split('?')[0]] || answer;
  } else {
    sent.push({ url, method: init.method, body: init.body && JSON.parse(init.body) });
    await context.answerWrites;
  }
  return { ok: answer.ok, status: answer.ok ? 200 : 400, json: async () => answer };
}
const store = {};
const context = vm.createContext({
  element, find, alerts, sent, tick, answerWrites: null, fetch: fetchStub, console, Intl, URL, URLSearchParams, Headers, navigator: {}, setInterval: () => 0,
  setTimeout: () => 0, clearTimeout: () => {}, requestAnimationFrame: () => 0, addEventListener: () => {},
  alert: text => alerts.push(text), confirm: () => true,
  location: { hash: '', href: 'http://mmw.test/', origin: 'http://mmw.test', search: '', reload: () => {} },
  history: { state: null, back: () => {}, pushState: () => {}, replaceState: () => {} },
  sessionStorage: { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }, removeItem: k => { delete store[k]; } },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  document: { ...element(), documentElement: element(), body: element(), querySelector: find,
    getElementById: id => find(`#${id}`), createElement: () => element() },
});
context.window = context;
for (const source of input.scripts) vm.runInContext(source, context);
// Let what the page does on load finish first.
tick().then(tick).then(tick).then(() => vm.runInContext(`(async () => { ${input.test} })()`, context)).then(
  result => process.stdout.write(JSON.stringify(result ?? null)),
  e => { console.error(e); process.exit(1); });
