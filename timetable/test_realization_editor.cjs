// Run with Node.js and jsdom: node --test timetable/test_realization_editor.cjs
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { JSDOM } = require(process.env.JSDOM_MODULE || 'jsdom');

async function editor(t, { duplicateGroups = false, scheduled = false } = {}) {
    function realization(index, extra = false) {
        const prefix = `act--42--${index}-`;
        const group = duplicateGroups ? '1' : String(index + 1);
        return `<div class="${extra ? 'extra_realization' : 'realization LV'}">
            <label for="id_${prefix}intended_size">Intended size</label>
            <input name="${prefix}intended_size" id="id_${prefix}intended_size" value="18">
            <input name="${prefix}id" id="id_${prefix}id" value="${extra ? '' : index + 1}">
            <input name="${prefix}activity" id="id_${prefix}activity" value="42">
            <select name="${prefix}groups" id="id_${prefix}groups" class="realization_group_select" multiple>
                <option value="1" ${!extra && group === '1' ? 'selected' : ''}>First group</option>
                <option value="2" ${!extra && group === '2' ? 'selected' : ''}>Second group</option>
            </select>
            <select name="${prefix}teachers" id="id_${prefix}teachers" class="realization_teacher_select" multiple>
                <option value="9" ${extra ? '' : 'selected'}>Manually assigned teacher</option>
            </select>
            <input type="checkbox" class="realization_delete" name="${prefix}DELETE" id="id_${prefix}DELETE"
                ${scheduled && !extra ? 'disabled' : ''}>
        </div>`;
    }
    const dom = new JSDOM(`<form><div class="realizations">
        <input name="act--42--TOTAL_FORMS" value="3">
        ${realization(0)}${realization(1)}${realization(2, true)}
        <button type="button" class="add_realization">Add</button>
    </div></form>`, { runScripts: 'outside-only' });
    t.after(() => dom.window.close());
    dom.window.eval(readFileSync(join(__dirname, '../friprosveta/static/js/jquery-1.7.1.min.js'), 'utf8'));
    dom.window.eval(readFileSync(join(__dirname, 'static/js/activities.js'), 'utf8'));
    await new Promise(resolve => dom.window.jQuery(resolve));
    return dom.window;
}

function selected(window, index) {
    return Array.from(window.document.getElementById(`id_act--42--${index}-groups`).selectedOptions,
        option => option.value);
}

test('opening the editor preserves existing duplicate group assignments', async t => {
    const window = await editor(t, { duplicateGroups: true });
    assert.deepEqual(selected(window, 0), ['1']);
    assert.deepEqual(selected(window, 1), ['1']);
});

test('removing one duplicate assignment preserves the other realization', async t => {
    const window = await editor(t, { duplicateGroups: true });
    window.jQuery('#id_act--42--1-groups').val([]).trigger('change');
    assert.deepEqual(selected(window, 0), ['1']);
    assert.deepEqual(selected(window, 1), []);
});

test('moving a group between realizations remains possible', async t => {
    const window = await editor(t);
    window.jQuery('#id_act--42--0-groups').val([]).trigger('change');
    window.jQuery('#id_act--42--1-groups').val(['1', '2']).trigger('change');
    assert.deepEqual(selected(window, 0), []);
    assert.deepEqual(selected(window, 1), ['1', '2']);
});

test('removing a realization makes its groups available on the remaining cycle', async t => {
    const window = await editor(t);
    window.document.getElementById('id_act--42--0-DELETE').click();
    window.jQuery('#id_act--42--1-groups').val(['1', '2']).trigger('change');
    assert.deepEqual(selected(window, 1), ['1', '2']);
    assert.equal(window.document.getElementById('id_act--42--0-DELETE').checked, true);
    assert.deepEqual(selected(window, 0), ['1']); // Preserve data until the server accepts deletion.
});

test('a scheduled realization cannot be hidden or have its assignments cleared by Delete', async t => {
    const window = await editor(t, { scheduled: true });
    window.document.getElementById('id_act--42--0-DELETE').click();
    assert.equal(window.document.getElementById('id_act--42--0-DELETE').checked, false);
    assert.deepEqual(selected(window, 0), ['1']);
    assert.notEqual(window.document.getElementById('id_act--42--0-DELETE').parentElement.style.display, 'none');
});

test('new realization section-size fields and labels have unique identifiers', async t => {
    const window = await editor(t);
    window.jQuery('.add_realization').trigger('click').trigger('click');
    const inputs = Array.from(window.document.querySelectorAll('input[name$="-intended_size"]'));
    assert.equal(inputs.length, 5);
    assert.equal(new Set(inputs.map(input => input.name)).size, 5);
    assert.equal(new Set(inputs.map(input => input.id)).size, 5);
    for (const input of inputs) {
        assert.equal(input.parentElement.querySelector('label').htmlFor, input.id);
    }
});

test('teachers without a Studis summary row can be deselected', async t => {
    const window = await editor(t);
    assert.doesNotThrow(() => window.jQuery('#id_act--42--0-teachers').val([]).trigger('change'));
    assert.equal(window.document.getElementById('id_act--42--0-teachers').selectedOptions.length, 0);
});
