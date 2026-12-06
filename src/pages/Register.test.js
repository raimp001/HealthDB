/**
 * The sign-up page used to have no form at all, so opening enrollment on the
 * server changed nothing anyone could see. These hold both directions: a form
 * appears only when the server says enrollment is open, and when it is closed
 * (or cannot be checked) the page offers the request route instead of a form
 * that would fail after someone typed their details.
 */
const React = require('react');
const { createRoot } = require('react-dom/client');
const { act } = require('react-dom/test-utils');
const { MemoryRouter, Routes, Route } = require('react-router-dom');

jest.mock('../lib/api', () => ({
  API_URL: '',
  apiFetch: jest.fn(),
  saveSession: jest.fn(),
  dashboardForRole: (role) => ({ patient: '/patient', researcher: '/research' }[role] || '/'),
}));
jest.mock('framer-motion', () => {
  const ReactLib = require('react');
  const motion = new Proxy({}, {
    get: (_, tag) => ({ children, ...rest }) => {
      ['initial', 'animate', 'exit', 'transition'].forEach((key) => delete rest[key]);
      return ReactLib.createElement(typeof tag === 'string' ? tag : 'div', rest, children);
    },
  });
  return { motion };
});

const { apiFetch, saveSession } = require('../lib/api');
const Register = require('./Register').default;

const STRONG = 'Str0ng!Passw0rd#2026';
let container;
let root;

function json(body) {
  return Promise.resolve({ json: () => Promise.resolve(body) });
}

async function render(path = '/register') {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root.render(React.createElement(MemoryRouter, { initialEntries: [path] },
      React.createElement(Routes, null,
        React.createElement(Route, { path: '/register', element: React.createElement(Register) }),
        React.createElement(Route, { path: '/patient', element: React.createElement('p', null, 'patient home') }),
        React.createElement(Route, { path: '/research', element: React.createElement('p', null, 'research home') }))));
  });
}

function type(selector, value) {
  const input = container.querySelector(selector);
  if (!input) throw new Error(`missing ${selector}`);
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  act(() => {
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

function click(selector) {
  const element = container.querySelector(selector);
  if (!element) throw new Error(`missing ${selector}`);
  act(() => { element.click(); });
}

async function submit() {
  const form = container.querySelector('form');
  if (!form) throw new Error('missing form');
  await act(async () => {
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });
}

beforeEach(() => { apiFetch.mockReset(); saveSession.mockReset(); });
afterEach(() => { act(() => root.unmount()); container.remove(); });

test('closed enrollment shows the request route and no form', async () => {
  apiFetch.mockImplementation(() => json({ open: false }));
  await render();
  expect(container.querySelector('form')).toBeNull();
  expect(container.textContent).toContain('Request pilot access');
});

test('a failed check falls back to the request route and says so', async () => {
  apiFetch.mockImplementation(() => Promise.reject(new Error('offline')));
  await render();
  expect(container.querySelector('form')).toBeNull();
  expect(container.textContent).toContain('couldn’t check whether sign-up is open');
});

test('open enrollment shows a form, and a patient lands in the patient portal', async () => {
  apiFetch.mockImplementation((url) => (url.endsWith('/registration')
    ? json({ open: true })
    : json({ access_token: 't', user: { id: '1', name: 'A', user_type: 'patient' } })));
  await render('/register?type=patient');

  expect(container.querySelector('input[value="patient"]').checked).toBe(true);
  type('#register-name', 'Asha');
  type('#register-email', ' asha@example.com ');
  type('#register-password', STRONG);
  click('input[name="acknowledged"]');
  await submit();

  const [url, options] = apiFetch.mock.calls[1];
  expect(url).toBe('/api/auth/register');
  expect(JSON.parse(options.body)).toEqual({
    name: 'Asha', email: 'asha@example.com', password: STRONG, user_type: 'patient', organization: null,
  });
  expect(saveSession).toHaveBeenCalled();
  expect(container.textContent).toContain('patient home');
});

test('a weak password is explained before anything is sent', async () => {
  apiFetch.mockImplementation(() => json({ open: true }));
  await render();
  type('#register-name', 'Lee');
  type('#register-email', 'lee@example.com');
  type('#register-password', 'short');
  click('input[name="acknowledged"]');
  await submit();

  expect(apiFetch).toHaveBeenCalledTimes(1);
  expect(container.querySelector('[role="alert"]').textContent).toContain('at least 12 characters');
});

test('the synthetic-data acknowledgement is required', async () => {
  apiFetch.mockImplementation(() => json({ open: true }));
  await render();
  type('#register-name', 'Lee');
  type('#register-email', 'lee@example.com');
  type('#register-password', STRONG);
  await submit();

  expect(apiFetch).toHaveBeenCalledTimes(1);
  expect(container.querySelector('[role="alert"]').textContent).toContain('real medical records');
});

test('the server’s reason is shown when it refuses', async () => {
  apiFetch.mockImplementation((url) => (url.endsWith('/registration')
    ? json({ open: true })
    : Promise.reject(new Error('Email already registered'))));
  await render();
  type('#register-name', 'Lee');
  type('#register-email', 'lee@example.com');
  type('#register-password', STRONG);
  click('input[name="acknowledged"]');
  await submit();

  expect(container.querySelector('[role="alert"]').textContent).toBe('Email already registered');
  expect(saveSession).not.toHaveBeenCalled();
});

test('institutions are never offered self-service sign-up', async () => {
  apiFetch.mockImplementation(() => json({ open: true }));
  await render('/register?type=institution');
  expect(container.querySelector('form')).toBeNull();
  expect(container.textContent).toContain('Institutional design partners');
});
