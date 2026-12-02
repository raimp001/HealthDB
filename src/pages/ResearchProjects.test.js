import React from 'react';
import { createRoot } from 'react-dom/client';
import { act } from 'react-dom/test-utils';
import { Link, MemoryRouter } from 'react-router-dom';
import ResearchProjects from './ResearchProjects';
import { apiRequest } from '../lib/api';
jest.mock('../lib/api', () => ({ apiRequest: jest.fn(), readSessionUser: () => ({ user_type: 'researcher' }) }));
jest.mock('../components/SiteFeasibility', () => () => null);
jest.mock('../components/WorkLedger', () => () => null);
let root, container;
const report = { id: 's1', name: 'Study one', revision: 1, listed: false, can_edit: true, plan: { question: 'Original question', population: '', exposure: '', outcome: '', analysis: '', impact: '', seeking: '', variables: [], milestones: [] } };
beforeEach(() => { global.IS_REACT_ACT_ENVIRONMENT = true; container = document.createElement('div'); root = createRoot(container); });
afterEach(() => { act(() => root.unmount()); jest.resetAllMocks(); });
function mocks(data = report) {
  apiRequest.mockImplementation((path, options) => {
    if (options?.method === 'PUT') return Promise.reject(new Error('The plan changed. Reload before saving.'));
    if (path === '/api/workspace/projects/s1') return Promise.resolve(data);
    if (path === '/api/workspace/opportunities') return Promise.resolve({ items: [], has_more: false });
    return Promise.resolve([]);
  });
}
test('conflicting save preserves user edits and blocks stale downloads', async () => {
  mocks();
  await act(async () => { root.render(<MemoryRouter initialEntries={['/projects?study=s1']}><ResearchProjects /></MemoryRouter>); });
  const question = [...container.querySelectorAll('textarea')][0];
  await act(async () => { Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(question, 'Revised research question'); question.dispatchEvent(new Event('input', { bubbles: true })); });
  const save = [...container.querySelectorAll('button')].find(b => b.textContent === 'Save plan');
  await act(async () => { save.closest('form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); });
  expect(container.textContent).toContain('The plan changed');
  expect(question.value).toBe('Revised research question');
  expect([...container.querySelectorAll('button')].find(b => b.textContent === 'Download plan JSON').disabled).toBe(true);
});
test('accepted collaborators see a read-only plan and discussion', async () => {
  mocks({ ...report, can_edit: false });
  await act(async () => { root.render(<MemoryRouter initialEntries={['/projects?study=s1']}><ResearchProjects /></MemoryRouter>); });
  expect(container.querySelector('fieldset').disabled).toBe(true);
  expect(container.textContent).not.toContain('Save plan');
  expect(container.textContent).toContain('Post update');
});

const otherStudy = { ...report, id: 's2', name: 'Study two' };
const discussion = study => [{ id: study.id, name: 'Coordinator', message: 'Update for ' + study.name }];

function mockStudyRequests(overrides = {}) {
  apiRequest.mockImplementation((path, options) => {
    if (overrides[path]) return overrides[path](options);
    if (path === '/api/workspace/projects') return Promise.resolve([report, otherStudy]);
    if (path === '/api/workspace/opportunities') return Promise.resolve({ items: [], has_more: false });
    for (const study of [report, otherStudy]) {
      const project = '/api/workspace/projects/' + study.id;
      if (path === project) return Promise.resolve(study);
      if (path === project + '/discussion') return Promise.resolve(discussion(study));
    }
    return Promise.resolve([]);
  });
}

async function renderStudyNavigation() {
  await act(async () => root.render(
    <MemoryRouter initialEntries={['/projects?study=s1']}>
      <Link to="/projects?study=s1">Open first study</Link>
      <Link to="/projects?study=s2">Open second study</Link>
      <ResearchProjects />
    </MemoryRouter>
  ));
}

function discussionEditor() {
  return [...container.querySelectorAll('label')]
    .find(label => label.textContent.includes('Suggest a change')).querySelector('textarea');
}

async function editDiscussion(text) {
  const editor = discussionEditor();
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(editor, text);
    editor.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

test('discussion drafts stay with their study and are restored when returning', async () => {
  mockStudyRequests();
  await renderStudyNavigation();
  const draft = 'Check the endpoint definition with the first team.';
  await editDiscussion(draft);
  await act(async () => container.querySelector('a[href$="study=s2"]').click());
  expect(discussionEditor().value).toBe('');
  expect(container.textContent).not.toContain('Update for Study one');
  await act(async () => container.querySelector('a[href$="study=s1"]').click());
  expect(discussionEditor().value).toBe(draft);
  expect(apiRequest.mock.calls.some(([, options]) => options?.method === 'POST')).toBe(false);
});

test('a late plan response cannot replace the newly selected project', async () => {
  let finishFirst;
  const firstPlan = new Promise(resolve => { finishFirst = resolve; });
  mockStudyRequests({ '/api/workspace/projects/s1': () => firstPlan });
  await renderStudyNavigation();
  await act(async () => container.querySelector('a[href$="study=s2"]').click());
  expect(container.textContent).toContain('Update for Study two');
  await act(async () => finishFirst(report));
  expect(container.textContent).toContain('Update for Study two');
  expect(container.textContent).not.toContain('Update for Study one');
  expect([...container.querySelectorAll('h2')].map(h => h.textContent)).toContain('Study two');
});

test('a post acknowledged after switching clears only the submitted study draft', async () => {
  let acknowledge;
  const post = new Promise(resolve => { acknowledge = resolve; });
  const path = '/api/workspace/projects/s1/discussion';
  mockStudyRequests({ [path]: options => options?.method === 'POST' ? post : Promise.resolve(discussion(report)) });
  await renderStudyNavigation();
  await editDiscussion('Update for the first team.');
  await act(async () => {
    discussionEditor().form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });
  await act(async () => container.querySelector('a[href$="study=s2"]').click());
  await editDiscussion('Question for the second team.');
  await act(async () => acknowledge({ status: 'posted' }));
  expect(discussionEditor().value).toBe('Question for the second team.');
  await act(async () => container.querySelector('a[href$="study=s1"]').click());
  expect(discussionEditor().value).toBe('');
  const posts = apiRequest.mock.calls.filter(([, options]) => options?.method === 'POST');
  expect(posts).toHaveLength(1);
  expect(posts[0][0]).toBe(path);
  expect(JSON.parse(posts[0][1].body)).toEqual({ message: 'Update for the first team.' });
});

test('myeloma scaffold is an unsaved private plan, not a live study or published listing', async () => {
  mocks({ ...report, revision: 0 });
  await act(async () => { root.render(<MemoryRouter initialEntries={['/projects?study=s1']}><ResearchProjects /></MemoryRouter>); });
  const scaffold = [...container.querySelectorAll('button')].find(b => b.textContent === 'Use myeloma pilot scaffold');
  await act(async () => { scaffold.click(); });
  expect(container.textContent).toContain('Unsaved edits');
  const listing = [...container.querySelectorAll('input[type="checkbox"]')].pop();
  expect(listing.checked).toBe(false);
  expect([...container.querySelectorAll('textarea')][0].value).toContain('myeloma bispecific');
  expect(apiRequest.mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false);
});
