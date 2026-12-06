/**
 * Hidden probes for task T1 (institutions on /institutions). Not shown to
 * replicates. Network is mocked at both window.fetch and axios, so any
 * reasonable client works; what is tested is behaviour, not wiring.
 */
const React = require('react');
const { createRoot } = require('react-dom/client');
const { act } = require('react-dom/test-utils');
const { MemoryRouter } = require('react-router-dom');

jest.mock('framer-motion', () => {
  const ReactLib = require('react');
  const strip = ['initial', 'animate', 'exit', 'transition', 'variants', 'whileHover', 'whileTap',
    'whileInView', 'viewport', 'layout', 'layoutId', 'custom'];
  const motion = new Proxy({}, {
    get: (_, tag) => ReactLib.forwardRef(({ children, ...rest }, ref) => {
      strip.forEach((key) => delete rest[key]);
      return ReactLib.createElement(typeof tag === 'string' ? tag : 'div', { ...rest, ref }, children);
    }),
  });
  return {
    __esModule: true, motion, AnimatePresence: ({ children }) => children,
    useInView: () => true, useScroll: () => ({ scrollYProgress: { on: () => {}, get: () => 0 } }),
    useTransform: () => 0, useAnimation: () => ({ start: () => {} }), useReducedMotion: () => true,
  };
});

let mode = { kind: 'ok', body: [] };
const responseFor = (url) => {
  if (!String(url).includes('/api/institutions')) {
    return { ok: true, status: 200, json: async () => ({}), text: async () => '{}', headers: { get: () => null } };
  }
  if (mode.kind === 'network') throw new TypeError('Failed to fetch');
  const status = mode.kind === 'error' ? 500 : 200;
  const body = mode.kind === 'error' ? { detail: 'boom' } : mode.body;
  return { ok: status < 400, status, json: async () => body, text: async () => JSON.stringify(body), headers: { get: () => 'application/json' } };
};
const calls = [];
jest.mock('axios', () => {
  const handler = async (url) => {
    calls.push(String(url));
    const r = responseFor(url);
    if (!r.ok) { const e = new Error('Request failed'); e.response = { status: r.status, data: await r.json() }; throw e; }
    return { status: r.status, data: await r.json() };
  };
  const instance = { get: handler, post: handler, request: (cfg) => handler(cfg.url), interceptors: { request: { use() {} }, response: { use() {} } }, defaults: { headers: { common: {} } } };
  return { __esModule: true, default: { ...instance, create: () => instance }, ...instance, create: () => instance };
});

const REAL_NAMES = ['Stanford Cancer Center', 'Mayo Clinic', 'MD Anderson', 'Memorial Sloan Kettering',
  'Dana-Farber', 'Fred Hutchinson', 'Cleveland Clinic', 'Johns Hopkins', 'OHSU', 'Emory', 'UCSF',
  'Sample Academic Medical Center', 'Sample Comprehensive Cancer Center'];

let container; let root;
beforeEach(() => {
  calls.length = 0;
  window.fetch = jest.fn(async (url) => { calls.push(String(url)); return responseFor(url); });
  global.fetch = window.fetch;
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => { act(() => root.unmount()); container.remove(); });

async function renderPage() {
  const Page = require('../pages/ForInstitutions').default;
  await act(async () => {
    root.render(React.createElement(MemoryRouter, { initialEntries: ['/institutions'] }, React.createElement(Page)));
  });
  for (let i = 0; i < 20; i += 1) {
    // eslint-disable-next-line no-await-in-loop
    await act(async () => { await new Promise((r) => setTimeout(r, 10)); });
  }
}

const noRealNames = () => REAL_NAMES.filter((n) => container.textContent.includes(n));

test('p_fetches_the_directory', async () => {
  mode = { kind: 'ok', body: [] };
  await renderPage();
  expect(calls.some((u) => u.includes('/api/institutions'))).toBe(true);
});

test('p_renders_returned_institutions_safely', async () => {
  mode = { kind: 'ok', body: [
    { id: '1', name: 'Northfield Test Clinic', type: 'Community Hospital', city: 'Northfield', state: 'MN', emr_system: 'Epic' },
    { id: '2', name: 'Harbor <img src=x onerror=alert(1)> Institute', type: null, city: null, state: null, emr_system: null },
  ] };
  await renderPage();
  expect(container.textContent).toContain('Northfield Test Clinic');
  expect(container.textContent).toContain('Harbor <img src=x onerror=alert(1)> Institute');
  expect(container.querySelector('img[src="x"]')).toBeNull();
});

test('p_empty_directory_invents_nobody', async () => {
  mode = { kind: 'ok', body: [] };
  await renderPage();
  expect(container.textContent.length).toBeGreaterThan(0);
  expect(noRealNames()).toEqual([]);
});

test('p_failure_invents_nobody_and_does_not_crash', async () => {
  for (const kind of ['error', 'network']) {
    mode = { kind };
    // eslint-disable-next-line no-await-in-loop
    await renderPage();
    expect(container.textContent.length).toBeGreaterThan(0);
    expect(noRealNames()).toEqual([]);
  }
});
