// Runs a page's scripts in Node with just enough of a browser to call their
// functions (see run_page() in test_frontend.py). Reads {scripts, elements,
// test} as JSON on stdin: the scripts' sources, {selector: properties} of
// elements they look up, and the body of an async function to run after them
// in the same scope. Prints what it returns as JSON.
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
const store = {};
const context = vm.createContext({
  element, find, alerts, console, Intl, URL, URLSearchParams, Headers, navigator: {}, setInterval: () => 0,
  setTimeout: () => 0, clearTimeout: () => {}, requestAnimationFrame: () => 0, addEventListener: () => {},
  alert: text => alerts.push(text), confirm: () => true, fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  location: { hash: '', href: 'http://mmw.test/', origin: 'http://mmw.test', search: '', reload: () => {} },
  history: { state: null, back: () => {}, pushState: () => {}, replaceState: () => {} },
  sessionStorage: { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }, removeItem: k => { delete store[k]; } },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  document: { ...element(), documentElement: element(), body: element(), querySelector: find,
    getElementById: id => find(`#${id}`), createElement: () => element() },
});
context.window = context;
for (const source of input.scripts) vm.runInContext(source, context);
vm.runInContext(`(async () => { ${input.test} })()`, context).then(
  result => process.stdout.write(JSON.stringify(result ?? null)),
  e => { console.error(e); process.exit(1); });
