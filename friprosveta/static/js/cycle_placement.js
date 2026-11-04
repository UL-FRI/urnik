document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('cycle-change-form');
    if (!form) return;
    const field = name => form.querySelector(`[name="${name}"]`);
    const operation = field('operation');
    const activity = field('activity');
    const teacher = field('teacher');
    const realization = field('realization');
    const day = field('day'), start = field('start'), room = field('room');
    const words = document.getElementById('cycle-placement-picker').dataset;
    const status = document.getElementById('cycle-availability-status');
    const list = document.getElementById('cycle-slot-list');
    const count = document.getElementById('cycle-slot-count');
    const selected = document.getElementById('cycle-selected-placement');
    const dayFilter = document.getElementById('cycle-day-filter');
    const roomFilter = document.getElementById('cycle-room-filter');
    const reload = document.getElementById('reload-cycle-availability');
    const preview = form.querySelector('[name="action"][value="preview"]');
    // Buttons named action shadow form.action; use the attribute instead.
    const url = form.getAttribute('action') || window.location.href;
    const csrf = field('csrfmiddlewaretoken').value;
    const needsPlacement = () => ['add', 'schedule'].includes(operation.value);
    const key = slot => `${slot.day}|${slot.start}|${slot.room_id}`;
    const currentChoice = () => ({day: day.value, start: start.value, room_id: room.value});
    const initial = currentChoice();
    let slots = [], generation = 0, controller = null;

    function message(text, error = false) {
        status.textContent = text;
        status.hidden = !text;
        status.classList.toggle('cycle-error', error);
    }

    function updatePreview() {
        preview.disabled = needsPlacement() && !(day.value && start.value && room.value);
    }

    function clearChoice() {
        day.value = start.value = room.value = '';
        selected.hidden = true;
        updatePreview();
    }

    function choose(slot) {
        day.value = slot.day;
        start.value = slot.start;
        room.value = String(slot.room_id);
        selected.textContent = `${selected.dataset.label} ${slot.day_label} ${slot.start}–${slot.end} · ${slot.room_label}`;
        selected.hidden = false;
        list.querySelectorAll('button').forEach(button => {
            const active = button.dataset.key === key(slot);
            button.setAttribute('aria-pressed', String(active));
            button.classList.toggle('selected', active);
        });
        updatePreview();
    }

    function renderSlots() {
        list.replaceChildren();
        const visible = slots.filter(slot => (!dayFilter.value || slot.day === dayFilter.value) &&
            (!roomFilter.value || String(slot.room_id) === roomFilter.value));
        count.textContent = `${count.dataset.label} ${visible.length} / ${slots.length}`;
        count.hidden = !slots.length;
        const fragment = document.createDocumentFragment();
        for (const slot of visible) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'cycle-slot';
            button.dataset.key = key(slot);
            const active = key(slot) === key(currentChoice());
            button.classList.toggle('selected', active);
            button.setAttribute('aria-pressed', String(active));
            const title = document.createElement('strong');
            title.textContent = `${slot.day_label} ${slot.start}–${slot.end}`;
            const detail = document.createElement('span');
            detail.textContent = `${slot.room_label} — ${slot.room_name} · ${words.capacity}: ${slot.capacity}`;
            button.append(title, detail);
            button.addEventListener('click', () => choose(slot));
            fragment.appendChild(button);
        }
        list.appendChild(fragment);
        message(!slots.length ? words.empty : !visible.length ? words.noMatches : '');
    }

    function populateFilter(select, options) {
        const previous = select.value;
        const all = select.options[0].cloneNode(true);
        select.replaceChildren(all);
        for (const [value, label] of options) select.appendChild(new Option(label, value));
        select.value = options.some(([value]) => value === previous) ? previous : '';
        select.disabled = !slots.length;
    }

    function updateSections() {
        form.querySelectorAll('[data-cycle-operations]').forEach(section => {
            const active = section.dataset.cycleOperations.split(' ').includes(operation.value);
            section.hidden = !active;
            section.querySelectorAll('input, select, textarea').forEach(input => { input.disabled = !active; });
            if (section.tagName === 'BUTTON') section.disabled = !active;
        });
        for (const input of [day, start, room]) input.disabled = !needsPlacement();
    }

    async function loadAvailability(previous = null) {
        const requestGeneration = ++generation;
        if (controller) controller.abort();
        controller = new AbortController();
        slots = [];
        list.replaceChildren();
        count.hidden = true;
        clearChoice();
        updateSections();
        dayFilter.disabled = roomFilter.disabled = true;
        if (!needsPlacement()) return;
        if (!activity.value || !teacher.value) { message(words.chooseTeam); return; }
        if (operation.value === 'schedule' && !realization.value) { message(words.chooseCycle); return; }
        const data = new FormData();
        data.set('action', 'available_slots');
        data.set('operation', operation.value);
        data.set('activity', activity.value);
        data.set('teacher', teacher.value);
        if (operation.value === 'schedule') data.set('realization', realization.value);
        message(words.loading);
        try {
            const response = await fetch(url, {method: 'POST', body: data,
                signal: controller.signal, headers: {'X-CSRFToken': csrf}});
            const result = await response.json().catch(() => null);
            if (requestGeneration !== generation) return;
            if (!response.ok || !result || !Array.isArray(result.slots)) {
                throw new Error(result && result.error || words.failed);
            }
            slots = result.slots;
            populateFilter(dayFilter, [...new Map(slots.map(slot => [slot.day, slot.day_label])).entries()]);
            populateFilter(roomFilter, [...new Map(slots.map(slot => [String(slot.room_id), slot.room_label])).entries()]
                .sort((a, b) => a[1].localeCompare(b[1])));
            renderSlots();
            if (previous && previous.day && previous.start && previous.room_id) {
                const match = slots.find(slot => key(slot) === key(previous));
                if (match) choose(match);
                else message(words.changed);
            }
        } catch (error) {
            if (requestGeneration !== generation || error.name === 'AbortError') return;
            clearChoice();
            message(error.message || words.failed, true);
        }
    }

    for (const input of [operation, activity, teacher, realization]) {
        input.addEventListener('change', () => loadAvailability());
    }
    for (const filter of [dayFilter, roomFilter]) filter.addEventListener('change', renderSlots);
    reload.addEventListener('click', () => loadAvailability(currentChoice()));
    loadAvailability(initial);
});
