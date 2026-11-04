// Run with Node.js/jsdom or Bun: bun test ./friprosveta/test_activity_time_grids.cjs
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const {JSDOM} = require(process.env.JSDOM_MODULE || 'jsdom');

function grid(id, levels, {blocked = false, locked = false, groupLocked = false} = {}) {
    return `<form id="${id}" data-activity-time-grid data-max-hate="5" data-max-want="15">
        <span data-preference-counts></span><span data-preference-error tabindex="-1"></span><table class="time_preferences activity-time-grid">
        <thead><tr><th>Time</th><th class="day">Monday</th></tr></thead><tbody>
        ${levels.map((level, index) => `<tr><th>${index + 7}:00</th>
            <td data-activity-time-cell ${blocked ? 'class="group-blocked"' : ''} ${groupLocked ? 'data-group-locked="true"' : ''}>
                <select class="activity-time-choice" aria-label="Monday ${index + 7}:00" ${locked || groupLocked ? 'disabled' : ''}>
                    ${['', 'HATE', 'CANT', 'WANT'].map(value => `<option value="${value}" ${value === level ? 'selected' : ''}>${value || 'Neutral'}</option>`).join('')}
                </select><input type="hidden" class="TTablePrefWeight" value="1.0">
                ${blocked ? '<details class="activity-time-group-details"><summary>Groups unavailable</summary><p>Group time preference</p></details><span data-own-choice hidden></span>' : ''}
            </td></tr>`).join('')}
        </tbody></table><button type="submit">Save times</button></form>`;
}

async function page(t, html) {
    const dom = new JSDOM(`<div class="preference-page"><section class="activity-time-page">${html}</section></div>`, {runScripts: 'outside-only', url: 'https://urnik.test/preferences/term/teacher_preferences/1'});
    t.after(() => dom.window.close());
    const style = dom.window.document.createElement('style');
    style.textContent = readFileSync(join(__dirname, 'static/css/preference_pages.css'), 'utf8')
        + readFileSync(join(__dirname, 'static/css/activity_time_preferences.css'), 'utf8');
    dom.window.document.head.appendChild(style);
    dom.window.document.querySelectorAll('[data-activity-time-grid]').forEach(form => {
        form.dataset.limitHate = 'Yellow limit reached. Clear a yellow cell first.';
        form.dataset.limitWant = 'Green limit reached. Clear a green cell first.';
    });
    dom.window.eval(readFileSync(join(__dirname, 'static/js/jquery-1.7.1.min.js'), 'utf8'));
    dom.window.eval(readFileSync(join(__dirname, '../timetable/static/js/preferences.js'), 'utf8'));
    dom.window.eval(readFileSync(join(__dirname, 'static/js/activity_time_preferences.js'), 'utf8'));
    await new Promise(resolve => setTimeout(resolve, 20));
    return dom.window;
}

test('the familiar grid hides selects and cycles colours separately for each activity', async t => {
    const window = await page(t, grid('first', Array(5).fill('HATE')) + grid('second', ['']));
    const cell = window.document.querySelector('#second td');
    const choice = cell.querySelector('select');
    assert.equal(choice.style.display, 'none');
    cell.click();
    assert.equal(choice.value, 'HATE');
    assert.equal(cell.getAttribute('bgcolor').toUpperCase(), '#FFFF00');
    assert.equal(window.document.querySelector('#second [data-preference-counts]').textContent, '1/5 · 0/15');
    assert.equal(window.document.querySelector('#first [data-preference-counts]').textContent, '5/5 · 0/15');
});

test('day-header clicks change only that activity grid', async t => {
    const window = await page(t, grid('first', ['WANT', 'WANT']) + grid('second', ['', '']));
    window.document.querySelector('#second th.day').click();
    assert.deepEqual([...window.document.querySelectorAll('#second select')].map(field => field.value), ['HATE', 'HATE']);
    assert.deepEqual([...window.document.querySelectorAll('#first select')].map(field => field.value), ['WANT', 'WANT']);
});

test('group details preserve the fourth-colour overlay without editing the teacher choice', async t => {
    const window = await page(t, grid('first', [''], {blocked: true}));
    const cell = window.document.querySelector('td');
    cell.querySelector('summary').click();
    assert.equal(cell.querySelector('select').value, '');
    cell.click();
    assert.equal(cell.querySelector('select').value, 'HATE');
    assert.equal(cell.classList.contains('group-blocked'), true);
    assert.equal(window.getComputedStyle(cell).backgroundColor, 'rgb(244, 241, 250)');
    assert.match(window.getComputedStyle(cell).backgroundImage, /repeating-linear-gradient/);
    assert.equal(cell.querySelector('[data-own-choice]').hidden, false);
    assert.equal(cell.querySelector('[data-own-choice]').textContent, 'HATE');
});

test('keyboard activation works while locked grids remain read-only', async t => {
    const window = await page(t, grid('first', ['']) + grid('locked', ['WANT'], {locked: true}));
    const cell = window.document.querySelector('#first td');
    cell.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
    assert.equal(cell.querySelector('select').value, 'HATE');
    window.document.querySelector('#locked td').click();
    assert.equal(window.document.querySelector('#locked select').value, 'WANT');
});

test('cycling skips yellow when its quota is full and still reaches red and green', async t => {
    const window = await page(t, grid('first', [...Array(5).fill('HATE'), '']));
    const cells = window.document.querySelectorAll('#first td');
    cells[5].click();
    assert.equal(cells[5].querySelector('select').value, 'CANT');
    cells[5].click();
    assert.equal(cells[5].querySelector('select').value, 'WANT');
    cells[5].click();
    assert.equal(cells[5].querySelector('select').value, '');
    cells[0].dispatchEvent(new window.MouseEvent('click', {shiftKey: true, bubbles: true}));
    assert.equal(cells[0].querySelector('select').value, '');
    cells[5].click();
    assert.equal(cells[5].querySelector('select').value, 'HATE');
});

test('over-limit grids show feedback immediately and recover after Delete clears a cell', async t => {
    const window = await page(t, grid('first', Array(6).fill('HATE')));
    const form = window.document.querySelector('form');
    assert.equal(form.querySelector('button[type="submit"]').disabled, true);
    assert.match(form.querySelector('[data-preference-error]').textContent, /Yellow limit/);
    assert.equal(form.dispatchEvent(new window.Event('submit', {cancelable: true})), false);
    form.querySelector('td').dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Delete', bubbles: true}));
    assert.equal(form.querySelector('button[type="submit"]').disabled, false);
    assert.equal(form.querySelector('[data-preference-error]').textContent, '');
});

test('a red cell clears normally when the green quota is full', async t => {
    const window = await page(t, grid('first', ['CANT', ...Array(15).fill('WANT')]));
    const form = window.document.querySelector('form');
    form.querySelector('td').click();
    assert.equal(form.querySelector('select').value, '');
    assert.equal(form.querySelector('[data-preference-counts]').textContent, '0/5 · 15/15');
    assert.equal(form.querySelector('button[type="submit"]').disabled, false);
});

test('full yellow and green quotas never trap coloured or hatched cells', async t => {
    const window = await page(t, grid('first', [...Array(5).fill('HATE'), ...Array(15).fill('WANT'), 'CANT'], {blocked: true}));
    const form = window.document.querySelector('form');
    const cells = form.querySelectorAll('td');
    cells[20].dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
    assert.equal(cells[20].querySelector('select').value, '');
    assert.equal(cells[20].classList.contains('group-blocked'), true);
    assert.equal(cells[20].querySelector('[data-own-choice]').hidden, true);
    cells[0].click();
    assert.equal(cells[0].querySelector('select').value, 'CANT');
    cells[0].click();
    assert.equal(cells[0].querySelector('select').value, '');
    assert.equal(form.querySelector('[data-preference-counts]').textContent, '4/5 · 15/15');
});

test('lecture group slots cannot be marked by clicking, keyboard or day headers', async t => {
    const window = await page(t, grid('lecture', ['', ''], {blocked: true, groupLocked: true})
        + grid('exercise', [''], {blocked: true}));
    const lecture = window.document.querySelector('#lecture');
    const cell = lecture.querySelector('td');
    cell.click();
    cell.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
    lecture.querySelector('th.day').click();
    assert.deepEqual([...lecture.querySelectorAll('select')].map(field => field.value), ['', '']);
    assert.equal(lecture.querySelector('[data-preference-counts]').textContent, '0/5 · 0/15');
    cell.querySelector('summary').click();
    assert.equal(cell.querySelector('details').open, true);
    window.document.querySelector('#exercise td').click();
    assert.equal(window.document.querySelector('#exercise select').value, 'HATE');
});

test('a full yellow quota does not block cycling to red or green', async t => {
    const window = await page(t, grid('first', [...Array(5).fill('HATE'), '', '']));
    const form = window.document.querySelector('form');
    const cells = form.querySelectorAll('td');
    cells[5].click();
    assert.equal(cells[5].querySelector('select').value, 'CANT');
    cells[6].click();
    cells[6].click();
    assert.equal(cells[6].querySelector('select').value, 'WANT');
    assert.equal(form.querySelector('[data-preference-counts]').textContent, '5/5 · 1/15');
    cells[6].click();
    assert.equal(cells[6].querySelector('select').value, '');
});

test('normal clicks cycle through every colour without selecting a tool', async t => {
    const window = await page(t, grid('first', ['CANT']) + grid('second', ['']));
    const first = window.document.querySelector('#first');
    first.querySelector('td').click();
    assert.equal(first.querySelector('select').value, 'WANT');
    first.querySelector('td').click();
    assert.equal(first.querySelector('select').value, '');
    window.document.querySelector('#second td').click();
    assert.equal(window.document.querySelector('#second select').value, 'HATE');
    first.querySelector('td').click();
    assert.equal(first.querySelector('select').value, 'HATE');
});
