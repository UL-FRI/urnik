// bun test ./friprosveta/test_resource_preferences.cjs (requires jsdom)
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const {JSDOM} = require(process.env.JSDOM_MODULE || 'jsdom');

const names = {1: 'Avditorna učilnica', 2: 'Računalnik', 3: 'Brez računalnika', 4: 'MacOS'};
function requirements(id, {selected = [], profiles = [[1, 3], [2, 4]], conflicts = [[3, 4]], radio = false, locked = false} = {}) {
    const rules = {room_profiles: profiles, conflicts, messages: {
        required: "Choose at least one option in '%(group)s'.",
        exactly_one: "Choose exactly one option in '%(group)s'.",
        conflict: "'%(first)s' cannot be combined with '%(second)s'.",
        no_room: 'No classroom supports: %(resources)s.',
        change_selection: 'Unselect the conflicting option first.',
    }};
    function group(ids, groupName, isRadio) {
        return `<fieldset data-resource-group data-group-name="${groupName}" data-required="true" data-exactly-one="${isRadio}">
            ${ids.map(resource => `<div class="resource-item"><label>
                <input type="${isRadio ? 'radio' : 'checkbox'}" name="${isRadio ? 'room-type' : 'requirements'}" value="${resource}"
                    data-resource-choice data-resource-id="${resource}" data-resource-name="${names[resource]}"
                    ${selected.includes(resource) ? 'checked' : ''} ${locked ? 'disabled' : ''}>${names[resource]}</label>
                ${isRadio ? `<input type="checkbox" hidden name="requirements" value="${resource}" data-resource-mirror="${resource}" ${selected.includes(resource) ? 'checked' : ''}>` : ''}
                <span data-resource-reason></span></div>`).join('')}
            <p data-resource-group-message></p>${isRadio ? '<button type="button" data-resource-clear>Clear</button>' : ''}
        </fieldset>`;
    }
    return `<form id="${id}" data-activity-requirements>
        <div data-resource-widget data-rules-id="${id}-rules" data-readonly="${locked}">
            <script type="application/json" id="${id}-rules">${JSON.stringify(rules)}</script>
            ${group([1, 2], 'Room type', radio)}${group([3, 4], 'Computer type', false)}
            <p data-resource-summary tabindex="-1"></p>
        </div>
        <input type="number" data-online-cycles min="0" max="3" step="1" value="2" ${locked ? 'disabled' : ''}
            data-range-message="Enter %(min)s to %(max)s cycles." data-step-message="Enter a whole number of online cycles.">
        <span data-cycle-error id="${id}-cycle-error"></span>
        <button type="submit" ${locked ? 'disabled' : ''}>Save requirements</button>
    </form>`;
}

function page(t, html) {
    const dom = new JSDOM(html, {runScripts: 'outside-only', url: 'https://urnik.test/preferences/term/teacher_preferences/1'});
    t.after(() => dom.window.close());
    dom.window.eval(readFileSync(join(__dirname, 'static/js/resource_preferences.js'), 'utf8'));
    return dom.window;
}
const choice = (window, id, resource) => window.document.querySelector(`#${id} [data-resource-id="${resource}"]`);
const save = (window, id) => window.document.querySelector(`#${id} button[type="submit"]`);

function delivery(id, count = 1, {readonly = false, selected = []} = {}) {
    return `<form id="${id}" data-course-delivery-form data-readonly="${readonly}">
        <input type="number" data-online-cycles min="0" max="3" step="1" value="${count}" ${readonly ? 'disabled' : ''}
            data-range-message="Enter %(min)s to %(max)s cycles." data-step-message="Enter whole cycles.">
        <span data-cycle-error id="${id}-error"></span>
        <fieldset data-course-cycle-choices ${readonly ? 'disabled' : ''} data-selection-message="%(selected)s / %(count)s cycles selected."
            data-limit-message="Unselect a cycle first.">
            <legend>Select cycles and assistants</legend>
            ${[1, 2, 3].map(value => `<label><input type="checkbox" name="online_realizations" value="${value}" ${selected.includes(value) ? 'checked' : ''} ${readonly ? 'disabled' : ''}>Assistant ${value}</label>`).join('')}
            <p data-course-selection-count></p>
        </fieldset>${readonly ? '' : '<button type="submit">Save selection</button>'}</form>`;
}

test('read-only delivery preserves checked cycles and cannot submit or re-enable controls', t => {
    const window = page(t, delivery('readonly', 1, {readonly: true, selected: [1]}) + delivery('editable'));
    const form = window.document.querySelector('#readonly');
    const boxes = form.querySelectorAll('[type="checkbox"]');
    assert.equal(form.querySelector('[data-online-cycles]').disabled, true);
    assert.equal(form.querySelector('fieldset').disabled, true);
    assert.equal(form.querySelector('button[type="submit"]'), null);
    boxes[0].click();
    boxes[0].closest('label').click();
    boxes[1].click();
    form.dispatchEvent(new window.Event('change', {bubbles: true}));
    assert.deepEqual([...boxes].map(field => field.checked), [true, false, false]);
    assert.ok([...boxes].every(field => field.disabled));
    assert.equal(form.dispatchEvent(new window.Event('submit', {cancelable: true})), false);
    window.document.querySelector('#editable [type="checkbox"]').click();
    assert.equal(save(window, 'editable').disabled, false);
    assert.deepEqual([...boxes].map(field => field.checked), [true, false, false]);
});

test('cycle selections cannot exceed the entered count and re-enable when unchecked', t => {
    const window = page(t, delivery('course') + delivery('other'));
    const form = window.document.querySelector('#course');
    const boxes = form.querySelectorAll('[type="checkbox"]');
    assert.equal(save(window, 'course').disabled, true);
    boxes[0].click();
    assert.equal(save(window, 'course').disabled, false);
    assert.equal(boxes[1].disabled, true);
    boxes[1].click();
    assert.equal(boxes[1].checked, false);
    assert.equal(form.querySelector('[data-course-selection-count]').textContent, '1 / 1 cycles selected.');
    assert.equal(window.document.querySelector('#other [type="checkbox"]').disabled, false);
    boxes[0].click();
    assert.equal(boxes[1].disabled, false);
    assert.equal(save(window, 'course').disabled, true);
});

test('raising the count enables more assistants and committing a lower count removes excess selections', t => {
    const window = page(t, delivery('course', 2));
    const form = window.document.querySelector('form');
    const count = form.querySelector('[data-online-cycles]');
    const boxes = form.querySelectorAll('[type="checkbox"]');
    boxes[0].click();
    boxes[1].click();
    assert.equal(boxes[2].disabled, true);
    count.value = '3';
    count.dispatchEvent(new window.Event('input', {bubbles: true}));
    assert.equal(boxes[2].disabled, false);
    boxes[2].click();
    assert.equal(save(window, 'course').disabled, false);
    count.value = '1';
    count.dispatchEvent(new window.Event('input', {bubbles: true}));
    assert.deepEqual([...boxes].map(field => field.checked), [true, true, true]);
    assert.equal(save(window, 'course').disabled, true);
    count.dispatchEvent(new window.Event('change', {bubbles: true}));
    assert.deepEqual([...boxes].map(field => field.checked), [true, false, false]);
    count.value = '0';
    count.dispatchEvent(new window.Event('change', {bubbles: true}));
    assert.ok([...boxes].every(field => !field.checked && field.disabled));
    assert.equal(save(window, 'course').disabled, false);
});

test('clearing and retyping a cycle count preserves selections throughout editing', t => {
    const window = page(t, delivery('course', 2));
    const form = window.document.querySelector('form');
    const count = form.querySelector('[data-online-cycles]');
    const boxes = form.querySelectorAll('[type="checkbox"]');
    boxes[0].click();
    boxes[1].click();
    for (const value of ['', '1', '1.5', '-1', '4']) {
        count.value = value;
        count.dispatchEvent(new window.Event('input', {bubbles: true}));
        assert.deepEqual([...boxes].map(field => field.checked), [true, true, false]);
        assert.equal(save(window, 'course').disabled, true);
    }
    count.value = '2';
    count.dispatchEvent(new window.Event('input', {bubbles: true}));
    count.dispatchEvent(new window.Event('change', {bubbles: true}));
    assert.deepEqual([...boxes].map(field => field.checked), [true, true, false]);
    assert.equal(save(window, 'course').disabled, false);
});

test('invalid committed counts preserve selections and submission remains blocked', t => {
    const window = page(t, delivery('course', 2));
    const form = window.document.querySelector('form');
    const count = form.querySelector('[data-online-cycles]');
    const boxes = form.querySelectorAll('[type="checkbox"]');
    boxes[0].click();
    boxes[1].click();
    count.value = '1.5';
    count.dispatchEvent(new window.Event('change', {bubbles: true}));
    assert.equal(form.dispatchEvent(new window.Event('submit', {cancelable: true})), false);
    assert.deepEqual([...boxes].map(field => field.checked), [true, true, false]);
    count.value = '';
    count.dispatchEvent(new window.Event('input', {bubbles: true}));
    assert.deepEqual([...boxes].map(field => field.checked), [true, true, false]);
    count.dispatchEvent(new window.Event('change', {bubbles: true}));
    assert.ok([...boxes].every(field => !field.checked));
    assert.equal(save(window, 'course').disabled, false);
});

test('required choices are explained before submit and auditory plus MacOS cannot be selected', t => {
    const window = page(t, requirements('first'));
    assert.equal(save(window, 'first').disabled, true);
    assert.match(window.document.querySelector('[data-resource-group-message]').textContent, /at least one/);
    choice(window, 'first', 1).click();
    assert.equal(choice(window, 'first', 4).disabled, true);
    assert.match(choice(window, 'first', 4).closest('.resource-item').textContent, /No classroom supports: Avditorna učilnica, MacOS/);
    choice(window, 'first', 4).click();
    assert.equal(choice(window, 'first', 4).checked, false);
    choice(window, 'first', 3).click();
    assert.equal(save(window, 'first').disabled, false);
});

test('options re-enable when conflicts are removed and forms stay independent', t => {
    const window = page(t, requirements('first') + requirements('second'));
    choice(window, 'first', 1).click();
    assert.equal(choice(window, 'first', 4).disabled, true);
    assert.equal(choice(window, 'second', 4).disabled, false);
    choice(window, 'first', 1).click();
    assert.equal(choice(window, 'first', 4).disabled, false);
    choice(window, 'first', 4).click();
    choice(window, 'first', 2).click();
    assert.equal(save(window, 'first').disabled, false);
    assert.equal(save(window, 'second').disabled, true);
});

test('explicit incompatibilities apply even when no room profiles are configured', t => {
    const window = page(t, requirements('first', {profiles: null, conflicts: [[1, 4]]}));
    choice(window, 'first', 1).click();
    assert.equal(choice(window, 'first', 4).disabled, true);
    assert.match(choice(window, 'first', 4).title, /cannot be combined/);
});

test('invalid legacy combinations are repairable and cannot be submitted', t => {
    const window = page(t, requirements('first', {selected: [1, 4]}));
    const form = window.document.querySelector('form');
    assert.equal(choice(window, 'first', 1).disabled, false);
    assert.equal(choice(window, 'first', 4).disabled, false);
    assert.equal(save(window, 'first').disabled, true);
    assert.equal(form.dispatchEvent(new window.Event('submit', {cancelable: true})), false);
    choice(window, 'first', 4).click();
    choice(window, 'first', 3).click();
    assert.equal(save(window, 'first').disabled, false);
    assert.equal(window.document.querySelector('[data-resource-summary]').textContent, '');
});

test('radio mirrors follow exactly-one choices and clearing permits changing groups', t => {
    const window = page(t, requirements('first', {selected: [1, 3], profiles: null, radio: true}));
    const form = window.document.querySelector('form');
    choice(window, 'first', 2).click();
    assert.deepEqual(new window.FormData(form).getAll('requirements').sort(), ['2', '3']);
    form.querySelector('[data-resource-clear]').click();
    assert.equal(save(window, 'first').disabled, true);
    assert.match(form.querySelector('[data-resource-group-message]').textContent, /exactly one/);
    choice(window, 'first', 1).click();
    assert.equal(save(window, 'first').disabled, false);
});

test('online cycle ranges and whole-session counts have immediate inline feedback', t => {
    const window = page(t, requirements('first', {selected: [1, 3]}));
    const field = window.document.querySelector('[data-online-cycles]');
    const error = window.document.querySelector('[data-cycle-error]');
    for (const value of ['4', '-.5']) {
        field.value = value;
        field.dispatchEvent(new window.Event('input', {bubbles: true}));
        assert.equal(save(window, 'first').disabled, true);
        assert.match(error.textContent, /Enter 0 to 3/);
    }
    field.value = '1.1234';
    field.dispatchEvent(new window.Event('input', {bubbles: true}));
    assert.match(error.textContent, /whole number/);
    field.value = '2';
    field.dispatchEvent(new window.Event('input', {bubbles: true}));
    assert.equal(save(window, 'first').disabled, false);
    assert.equal(error.textContent, '');
    field.value = '0';
    field.dispatchEvent(new window.Event('input', {bubbles: true}));
    assert.equal(save(window, 'first').disabled, false);
    field.value = '';
    field.dispatchEvent(new window.Event('input', {bubbles: true}));
    assert.equal(save(window, 'first').disabled, false);
});

test('locked controls and submit buttons are never re-enabled', t => {
    const window = page(t, requirements('first', {selected: [1, 3], locked: true}));
    assert.equal(choice(window, 'first', 1).disabled, true);
    assert.equal(save(window, 'first').disabled, true);
    window.document.querySelector('form').dispatchEvent(new window.Event('change', {bubbles: true}));
    assert.equal(choice(window, 'first', 4).disabled, true);
    assert.equal(save(window, 'first').disabled, true);
});
