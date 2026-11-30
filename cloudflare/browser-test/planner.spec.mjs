import { readFile } from 'node:fs/promises';
import { test, expect } from '@playwright/test';

const workRowButton = page => page.getByRole('button', { name: '오늘의 중식 행 열 편집' });
const workColumns = page => page.locator('#notebook-home [data-row="work"] > .preview-column');

async function expectWorkWidths(page, expected) {
  await expect.poll(() => workColumns(page).evaluateAll(columns => columns.map(column => Number(column.dataset.ratio)))).toEqual(expected);
}

async function editWorkWidths(page) {
  await workRowButton(page).click();
  await page.getByRole('button', { name: '너비 같게' }).click();
  await expectWorkWidths(page, [50, 50]);
}

async function completeQuestionnaire(page, { dailySync = false, empty = false } = {}) {
  await page.goto('/setup');
  if (dailySync) {
    await page.locator('#region').fill('충남');
    await page.locator('#schoolName').fill('가상고등학교');
  } else {
    await page.locator('#schoolDeferred').check();
  }
  await page.locator('#schoolLevel').selectOption('고등학교');
  await page.locator('#academicYear').fill('2027');
  await page.locator('#next').click();
  await page.locator('#subjects').fill('과학');
  await page.locator('#classes').fill('1학년 1반');
  await page.locator('#homeroom-no').check();
  await page.locator('#notionLocation-help').check();
  await page.locator('#sharing-private').check();
  await page.locator('#next').click();
  await page.locator('#modules-none').click();
  await page.locator('#forms-none').click();
  await page.locator('#next').click();
  await page.locator('#timetable-empty').check();
  await page.locator('#periods').fill('8');
  await page.locator(dailySync ? '#neis-daily' : '#neis-later').check();
  await page.locator('#next').click();
  if (empty) await page.locator('#demo-empty').check();
  await page.locator('#next').click();
}

async function reviewLayout(page) {
  const tabs = page.locator('#preview-tabs [role="tab"]');
  await expect(tabs).toHaveCount(4);
  for (const tab of await tabs.all()) await tab.click();
  await page.locator('#review-confirm').check();
  return page.locator('#preview-prompt-output').inputValue();
}

test('new setup requests one related sample and basic workflows without enabling optional modules', async ({ page }) => {
  await completeQuestionnaire(page);
  await expect(page.locator('footer')).toContainText('공통 질문지 v4');
  const prompt = await page.locator('#prompt-output').inputValue();
  const data = JSON.parse(prompt.match(/```json\n([\s\S]*)\n```$/)[1]);
  expect(data.Q05W.preset).toBe('basic');
  expect(data.Q05W.features.sort()).toEqual(['class_hub', 'lesson_links', 'student_history']);
  expect(Object.values(data.Q05.modules)).not.toContain(true);
  expect(data.Q09.demo).toBe('linked');
  await page.getByRole('link', { name: /이 설정으로 네 화면/ }).click();
  await expect(page.locator('#preview-shell')).toBeVisible();
  expect(await reviewLayout(page)).toContain('demo:"linked"');
});

test('empty choice survives a preview reload and clears when importing an independent layout file', async ({ page }) => {
  await completeQuestionnaire(page, { empty: true });
  await page.getByRole('link', { name: /이 설정으로 네 화면/ }).click();
  await expect(page.locator('#preview-shell')).toBeVisible();
  await page.reload();
  await expect(page.locator('#preview-shell')).toBeVisible();
  expect(await reviewLayout(page)).toContain('demo:false');
  const downloading = page.waitForEvent('download');
  await page.locator('#download-bundle').click();
  const file = await downloading;
  const path = await file.path();
  const bundle = JSON.parse(await readFile(path, 'utf8'));
  expect(bundle.selection).not.toHaveProperty('demo');
  await page.locator('#load-bundle').setInputFiles(path);
  await expect(page.locator('#page-progress')).toHaveText('1 / 4 확인');
  expect(await reviewLayout(page)).not.toContain('demo:false');
  await page.reload();
  expect(await reviewLayout(page)).not.toContain('demo:false');
});

test('older preview drafts reuse the existing setup sample choice and preserve their own layout', async ({ page }) => {
  await page.goto('/preview');
  await page.evaluate(() => {
    sessionStorage.setItem('teacher-planner-setup-v1', JSON.stringify({version: 3, answers: {demo: 'sample', periods: '5'}}));
    sessionStorage.setItem('teacher-planner-preview-v1', JSON.stringify({version: 2,
      selection: {modules: [], forms: [], homeroom: false, school_links: false, periods: 8}, layout_overrides: {},
    }));
  });
  await page.reload();
  await expect(page.locator('#preview-periods')).toHaveValue('8');
  expect(await reviewLayout(page)).toContain('demo:true');
});

test('an older questionnaire keeps its full sample and deferred workflow choice on reload', async ({ page }) => {
  await page.goto('/setup');
  await page.evaluate(() => sessionStorage.setItem('teacher-planner-setup-v1', JSON.stringify({
    version: 3, answers: {demo: 'sample', workflows: null}, step: 4, highestStep: 4,
  })));
  await page.reload();
  await expect(page.getByRole('radio', { name: '이전 설문의 전체 가상 예시 유지' })).toBeChecked();
  await page.locator('#previous').click();
  await page.locator('#previous').click();
  await expect(page.getByRole('button', { name: '연결 구성은 나중에' })).toHaveAttribute('aria-pressed', 'true');
  await page.locator('#workflows-preset-basic').click();
  await page.getByRole('button', { name: '연결 구성은 나중에' }).click();
  await page.reload();
  await expect(page.getByRole('button', { name: '연결 구성은 나중에' })).toHaveAttribute('aria-pressed', 'true');
});

test('setup keeps a saved workflow choice while the catalog is unavailable', async ({ page }) => {
  await page.goto('/setup');
  await expect(page.locator('#region')).toBeVisible();
  const draft = JSON.stringify({
    version: 4, step: 2, highestStep: 2,
    answers: {workflows: {preset: 'basic', features: ['student_history', 'class_hub', 'lesson_links']}, demo: 'empty'},
  });
  await page.evaluate(value => sessionStorage.setItem('teacher-planner-setup-v1', value), draft);
  const catalogRoute = '**/workflow-catalog.json';
  await page.route(catalogRoute, route => route.fulfill({status: 503, body: 'unavailable'}));
  await page.reload();
  await expect(page.locator('#catalog-error')).toBeVisible();
  await expect(page.locator('#setup-form')).toBeHidden();
  expect(await page.evaluate(() => sessionStorage.getItem('teacher-planner-setup-v1'))).toBe(draft);
  await page.unroute(catalogRoute);
  await page.getByRole('button', {name: '다시 불러오기'}).click();
  await expect(page.locator('#workflows-preset-basic')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#step-title')).toBeFocused();
  await expect(page.locator('#catalog-error')).toBeHidden();
});

test('daily sync setup prompt points to the public Worker', async ({ page }) => {
  await completeQuestionnaire(page, { dailySync: true });
  await page.getByText('생성된 요청문 살펴보기', { exact: true }).click();
  const output = page.getByRole('textbox', { name: 'AI용 요청문' });
  await expect(output).toBeVisible();
  const prompt = await output.inputValue();
  expect(prompt.match(/https:\/\/[\w.-]+\.workers\.dev\b/g)).toEqual([
    'https://notion-teacher-planner.rune-daeg.workers.dev',
  ]);
});

test('a recommended preset keeps custom columns and exports all four pages', async ({ page }) => {
  await page.goto('/preview');
  await expect(page.locator('#preview-workflow-picker-preset-basic')).toHaveAttribute('aria-pressed', 'true');
  await editWorkWidths(page);
  await page.getByRole('link', { name: '기능 · 예시', exact: true }).click();
  await page.locator('#workflow-picker-preset-recommended').click();
  await page.getByRole('link', { name: '배치 미리보기', exact: true }).click();
  await expectWorkWidths(page, [50, 50]);
  await expect(page.locator('#preview-module-assessment')).toBeChecked();
  await expect(page.locator('#preview-error')).toBeHidden();

  for (const tab of await page.locator('#preview-tabs [role="tab"]').all()) {
    await tab.click();
    const panelId = await tab.getAttribute('aria-controls');
    await expect(page.locator('#' + panelId)).toBeVisible();
  }
  await page.locator('#review-confirm').check();
  const downloaded = page.waitForEvent('download');
  await page.locator('#download-bundle').click();
  const file = await downloaded;
  expect(file.suggestedFilename()).toBe('reviewed-layout.json');
  const bundle = JSON.parse(await readFile(await file.path(), 'utf8'));
  expect(Object.keys(bundle.pages).sort()).toEqual(['classroom', 'home', 'planning', 'teaching']);
  expect(bundle.selection.workflows.preset).toBe('recommended');
  const work = bundle.layout_overrides.home.find(row => row.id === 'work');
  expect(work.columns.map(column => column.ratio)).toEqual([50, 50]);
  expect(bundle.pages.home.sections.assessment).toBeDefined();
});

test('reload restores the latest layout and options after arriving from setup', async ({ page }) => {
  await completeQuestionnaire(page);
  await page.getByRole('link', { name: /이 설정으로 네 화면/ }).click();
  await expect(page.locator('#preview-shell')).toBeVisible();
  await page.getByText('양식 · 시간표 설정', { exact: true }).click();
  const periods = page.getByLabel('하루에 표시할 교시');
  await expect(periods).toHaveValue('8');
  await periods.fill('6');
  await periods.press('Tab');
  await editWorkWidths(page);
  const sectionOrder = () => page.locator('#notebook-home .notion-section').evaluateAll(sections => sections.map(section => section.dataset.section));
  const originalOrder = await sectionOrder();
  await page.locator('#move-handle-home-matrix').click();
  await page.locator('#move-target').selectOption('briefing');
  await page.locator('#move-position').selectOption('row-before');
  await page.getByRole('button', { name: '옮기기', exact: true }).click();
  const editedOrder = await sectionOrder();
  expect(editedOrder).not.toEqual(originalOrder);
  expect(editedOrder.indexOf('matrix')).toBe(editedOrder.indexOf('briefing') - 1);
  await page.reload();
  await expectWorkWidths(page, [50, 50]);
  expect(await sectionOrder()).toEqual(editedOrder);
  await expect(periods).toHaveValue('6');
});

test('refresh and new preset handoffs preserve free text and per-feature drafts', async ({ page }) => {
  await page.goto('/features');
  await page.getByRole('link', { name: '기존 수첩에 추가' }).click();
  const goal = '학생별 상담 이력을 최신순으로 보여주세요';
  const details = '완료된 상담 기록도 보존해 주세요.';
  await page.locator('#goal').fill(goal);
  await page.locator('#fine-tune summary').click();
  await page.locator('#location').selectOption('classroom');
  await page.locator('#view').selectOption('list');
  await page.locator('#fields').fill('상담일과 후속 조치');
  await page.locator('#details').fill(details);
  await page.reload();
  await expect(page.locator('#goal')).toHaveValue(goal);
  await expect(page.locator('#details')).toHaveValue(details);
  await expect(page.locator('#location')).toHaveValue('classroom');
  await expect(page.locator('#view')).toHaveValue('list');
  await expect(page.locator('#fields')).toHaveValue('상담일과 후속 조치');
  await page.locator('#feature-weekly-tasks').check();
  await page.locator('#goal').fill('금요일까지의 업무');
  await page.reload();
  await expect(page.locator('#feature-weekly-tasks')).toBeChecked();
  await expect(page.locator('#goal')).toHaveValue('금요일까지의 업무');
  await page.getByRole('link', { name: '기능 · 예시', exact: true }).click();
  await page.locator('#workflow-picker-preset-recommended').click();
  await page.getByRole('link', { name: '기존 수첩에 추가' }).click();
  await expect(page.locator('#goal')).toHaveValue(goal);
  await page.locator('#generate-prompt').click();
  const prompt = page.locator('#edit-prompt-output');
  await expect(prompt).toHaveValue(/추천 설정/);
  expect(await prompt.inputValue()).toContain(details);
});

test('student history and collection use the same submission record', async ({ page }) => {
  await page.goto('/features');
  const history = page.locator('#example-student_history');
  const collection = page.locator('#example-submissions');
  await history.getByRole('button', { name: /미제출/ }).click();
  const pending = history.getByRole('table');
  await expect(pending).not.toContainText('체험학습 동의서');
  await history.getByRole('combobox').selectOption('가상학생 B');
  await expect(pending).toContainText('체험학습 동의서');
  await expect(pending).toContainText('미제출');
  const status = collection.getByLabel('가상학생 B 제출 상태');
  await status.selectOption('제출');
  await expect(history.getByRole('combobox')).toHaveValue('가상학생 B');
  await expect(pending).not.toContainText('체험학습 동의서');
  await expect(collection).toContainText('66.7%');
  await status.selectOption('보완 요청');
  await expect(pending).toContainText('보완 요청');
  await expect(collection).toContainText('33.3%');
});

test('keyboard focus enters the column editor and returns to the same row after a redraw', async ({ page }) => {
  await page.goto('/preview');
  const trigger = workRowButton(page);
  await trigger.focus();
  await page.keyboard.press('Enter');
  const panel = page.locator('#columns-panel');
  await expect(panel).toBeVisible();
  await expect(panel.locator(':focus')).toHaveCount(1);
  await page.keyboard.press('Tab');
  await expect(panel.locator(':focus')).toHaveCount(1);
  await page.getByRole('button', { name: '너비 같게' }).press('Enter');
  await expectWorkWidths(page, [50, 50]);
  await page.getByRole('button', { name: '열 편집 닫기' }).press('Enter');
  await expect(panel).toBeHidden();
  await expect(trigger).toBeFocused();
});
