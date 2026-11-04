// Run with Node.js and jsdom: node --test friprosveta/test_cycle_placement.cjs
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { JSDOM } = require(process.env.JSDOM_MODULE || 'jsdom');
const tick = () => new Promise(resolve => setImmediate(resolve));
const slots = [
    {day: 'MON', day_label: 'Monday', start: '08:00', end: '10:00', room_id: 1, room_label: 'PR1', room_name: 'Lab 1', capacity: 18},
    {day: 'MON', day_label: 'Monday', start: '10:00', end: '12:00', room_id: 2, room_label: 'PR2', room_name: 'Lab 2', capacity: 30},
    {day: 'TUE', day_label: 'Tuesday', start: '08:00', end: '10:00', room_id: 2, room_label: 'PR2', room_name: 'Lab 2', capacity: 30},
];

async function page(t, fetch = async () => ({ok: true, json: async () => ({slots})})) {
    const dom = new JSDOM(`<form id="cycle-change-form" method="post">
        <input name="csrfmiddlewaretoken" value="token">
        <select name="operation"><option value="add">Add</option><option value="schedule">Schedule</option><option value="retire">Retire</option></select>
        <select name="activity"><option value="1">Labs</option><option value="2">Tutorials</option></select>
        <select name="teacher"><option value="1">Teacher</option><option value="2">Other</option></select>
        <div data-cycle-operations="schedule retire"><select name="realization"><option value="10">Cycle</option></select></div>
        <input type="hidden" name="day"><input type="hidden" name="start"><input type="hidden" name="room">
        <fieldset id="cycle-placement-picker" data-cycle-operations="add schedule"
            data-choose-team="Choose team" data-choose-cycle="Choose cycle" data-loading="Loading"
            data-empty="No allocations" data-failed="Failed" data-changed="Choose another slot"
            data-no-matches="No filter matches" data-capacity="Capacity">
            <select id="cycle-day-filter"><option value="">All days</option></select>
            <select id="cycle-room-filter"><option value="">All rooms</option></select>
            <p id="cycle-availability-status"></p><p id="cycle-slot-count" data-label="Matching:"></p>
            <div id="cycle-slot-list"></div><p id="cycle-selected-placement" data-label="Selected:"></p>
        </fieldset>
        <button type="button" id="reload-cycle-availability" data-cycle-operations="add schedule">Refresh</button>
        <button name="action" value="preview">Preview</button>
    </form>`, {url: 'https://urnik.test/cycles/term/course/', runScripts: 'outside-only'});
    t.after(() => dom.window.close());
    dom.window.fetch = fetch;
    dom.window.eval(readFileSync(join(__dirname, 'static/js/cycle_placement.js'), 'utf8'));
    await tick();
    return dom.window;
}
const buttons = window => [...window.document.querySelectorAll('#cycle-slot-list button')];
function change(window, selector, value) {
    const element = window.document.querySelector(selector);
    element.value = value;
    element.dispatchEvent(new window.Event('change', {bubbles: true}));
}

test('all allocations are listed and day/room filters work together', async t => {
    const window = await page(t);
    assert.equal(buttons(window).length, 3);
    assert.match(buttons(window)[0].textContent, /Monday 08:00–10:00/);
    change(window, '#cycle-day-filter', 'MON');
    assert.equal(buttons(window).length, 2);
    change(window, '#cycle-room-filter', '2');
    assert.equal(buttons(window).length, 1);
    assert.equal(buttons(window)[0].dataset.key, 'MON|10:00|2');
    change(window, '#cycle-day-filter', 'TUE');
    change(window, '#cycle-room-filter', '1');
    assert.equal(buttons(window).length, 0);
    assert.equal(window.document.getElementById('cycle-availability-status').textContent, 'No filter matches');
});

test('a row selects the full placement and browsing filters preserve that choice', async t => {
    const window = await page(t);
    const form = window.document.getElementById('cycle-change-form');
    buttons(window)[1].click();
    const data = new window.FormData(form);
    assert.deepEqual([data.get('day'), data.get('start'), data.get('room')], ['MON', '10:00', '2']);
    assert.equal(form.querySelector('[value="preview"]').disabled, false);
    change(window, '#cycle-day-filter', 'TUE');
    assert.equal(new window.FormData(form).get('day'), 'MON');
    change(window, '#cycle-day-filter', 'MON');
    assert.equal(buttons(window).filter(button => button.getAttribute('aria-pressed') === 'true').length, 1);
});

test('changing the teaching team clears the selection and ignores an older response', async t => {
    const pending = [];
    const window = await page(t, () => new Promise(resolve => pending.push(resolve)));
    change(window, '[name="teacher"]', '2');
    pending[1]({ok: true, json: async () => ({slots: [slots[2]]})});
    await tick();
    buttons(window)[0].click();
    pending[0]({ok: true, json: async () => ({slots})});
    await tick();
    assert.equal(buttons(window).length, 1);
    assert.equal(window.document.querySelector('[name="day"]').value, 'TUE');
    change(window, '[name="activity"]', '2');
    assert.equal(window.document.querySelector('[name="day"]').value, '');
    assert.equal(window.document.querySelector('[value="preview"]').disabled, true);
});

test('refresh rejects a selection which is no longer available', async t => {
    let current = slots;
    const window = await page(t, async () => ({ok: true, json: async () => ({slots: current})}));
    buttons(window)[0].click();
    current = [slots[2]];
    window.document.getElementById('reload-cycle-availability').click();
    await tick();
    assert.equal(window.document.querySelector('[name="day"]').value, '');
    assert.equal(window.document.querySelector('[value="preview"]').disabled, true);
    assert.equal(window.document.getElementById('cycle-availability-status').textContent, 'Choose another slot');
});

test('retirement needs no placement and cannot submit an old slot', async t => {
    const window = await page(t);
    buttons(window)[0].click();
    change(window, '[name="operation"]', 'retire');
    const form = window.document.getElementById('cycle-change-form');
    assert.equal(form.querySelector('[value="preview"]').disabled, false);
    assert.equal(new window.FormData(form).has('day'), false);
    assert.equal(window.document.getElementById('cycle-placement-picker').hidden, true);
});

test('request uses the page URL despite buttons named action and displays errors', async t => {
    const window = await page(t, async (url, options) => {
        assert.equal(url, 'https://urnik.test/cycles/term/course/');
        assert.equal(options.body.get('action'), 'available_slots');
        assert.equal(options.headers['X-CSRFToken'], 'token');
        return {ok: false, json: async () => ({error: 'Refresh Studis first'})};
    });
    assert.equal(window.document.getElementById('cycle-availability-status').textContent, 'Refresh Studis first');
    assert.equal(window.document.querySelector('[value="preview"]').disabled, true);
});
