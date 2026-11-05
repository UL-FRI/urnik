/* Validate each activity's requirements from server-provided resource rules. */
(function () {
    "use strict";
    function format(message, values) {
        return message.replace(/%\(([^)]+)\)s/g, function (_match, name) { return String(values[name]); });
    }

    function resourceWidget(root) {
        const rulesNode = document.getElementById(root.dataset.rulesId);
        if (!rulesNode || root.dataset.readonly === "true") return null;
        const rules = JSON.parse(rulesNode.textContent);
        const choices = Array.from(root.querySelectorAll("[data-resource-choice]"));
        const groups = Array.from(root.querySelectorAll("[data-resource-group]"));
        const fixedDisabled = new Set(choices.filter(choice => choice.disabled));
        const profiles = rules.room_profiles === null ? null : rules.room_profiles.map(ids => new Set(ids.map(String)));
        const conflicts = new Set();
        rules.conflicts.forEach(function (pair) {
            conflicts.add(String(pair[0]) + ":" + String(pair[1]));
            conflicts.add(String(pair[1]) + ":" + String(pair[0]));
        });
        function selectionProblem(selection) {
            for (let first = 0; first < selection.length; first += 1) {
                for (let second = first + 1; second < selection.length; second += 1) {
                    if (conflicts.has(selection[first].value + ":" + selection[second].value)) {
                        return format(rules.messages.conflict, {
                            first: selection[first].dataset.resourceName, second: selection[second].dataset.resourceName,
                        });
                    }
                }
            }
            if (selection.length && profiles !== null && !profiles.some(profile => selection.every(choice => profile.has(choice.value)))) {
                return format(rules.messages.no_room, {resources: selection.map(choice => choice.dataset.resourceName).join(", ")});
            }
            return "";
        }
        function update() {
            const selected = choices.filter(choice => choice.checked);
            const problem = selectionProblem(selected);
            let valid = !problem;
            choices.forEach(function (choice) {
                choice.setCustomValidity("");
                const group = choice.closest("[data-resource-group]");
                const otherChoices = selected.filter(other => other !== choice && !(
                    choice.type === "radio" && other.closest("[data-resource-group]") === group
                ));
                const reason = choice.checked ? "" : selectionProblem(otherChoices.concat(choice));
                choice.disabled = fixedDisabled.has(choice) || Boolean(reason);
                choice.setAttribute("aria-invalid", String(Boolean(problem && choice.checked)));
                const item = choice.closest(".resource-item");
                item.dataset.unavailable = String(Boolean(reason));
                item.querySelector("[data-resource-reason]").textContent = reason ? reason + " " + rules.messages.change_selection : "";
                choice.title = reason;
            });
            groups.forEach(function (group) {
                const controls = choices.filter(choice => choice.closest("[data-resource-group]") === group);
                const count = controls.filter(choice => choice.checked).length;
                let message = "";
                if (group.dataset.exactlyOne === "true" && count !== 1) {
                    message = format(rules.messages.exactly_one, {group: group.dataset.groupName});
                } else if (group.dataset.required === "true" && count === 0) {
                    message = format(rules.messages.required, {group: group.dataset.groupName});
                }
                const status = group.querySelector("[data-resource-group-message]");
                if (status) status.textContent = message;
                group.dataset.invalid = String(Boolean(message));
                if (message) {
                    valid = false;
                    const field = controls.find(choice => !choice.disabled);
                    if (field) {
                        field.setCustomValidity(message);
                        field.setAttribute("aria-invalid", "true");
                    }
                }
            });
            root.querySelectorAll("[data-resource-mirror]").forEach(function (mirror) {
                const source = choices.find(choice => choice.value === mirror.dataset.resourceMirror);
                mirror.checked = Boolean(source && source.checked);
                mirror.disabled = !source || source.disabled;
            });
            root.querySelector("[data-resource-summary]").textContent = problem;
            if (problem) {
                const first = selected.find(choice => !choice.disabled);
                if (first) first.setCustomValidity(problem);
            }
            return valid;
        }
        return {root: root, update: update};
    }

    document.querySelectorAll("[data-activity-requirements], [data-course-delivery-form]").forEach(function (form) {
        if (form.dataset.readonly === "true") {
            form.addEventListener("submit", function (event) { event.preventDefault(); });
            return;
        }
        const widgets = Array.from(form.querySelectorAll("[data-resource-widget]")).map(resourceWidget).filter(Boolean);
        const cycles = Array.from(form.querySelectorAll("[data-online-cycles], [data-site-cycles]"));
        const buttons = Array.from(form.querySelectorAll('button[type="submit"], input[type="submit"]'));
        const fixedDisabled = new Set(buttons.filter(button => button.disabled));
        const cycleChoices = form.querySelector("[data-course-cycle-choices]");
        const cycleBoxes = cycleChoices ? Array.from(cycleChoices.querySelectorAll('input[type="checkbox"]')) : [];
        const fixedCycleDisabled = new Set(cycleBoxes.filter(field => field.disabled));
        let lastCycleCount = 0;
        let valid = true;
        function update(commitCount = false) {
            valid = widgets.map(widget => widget.update()).every(Boolean);
            cycles.forEach(function (field) {
                if (field.disabled) return;
                field.setCustomValidity("");
                let message = "";
                const value = field.valueAsNumber;
                if (field.validity.badInput || (field.value !== "" && (!Number.isFinite(value) || value < Number(field.min) || value > Number(field.max)))) {
                    message = format(field.dataset.rangeMessage, {min: field.min, max: field.max});
                } else if (field.value !== "" && field.validity.stepMismatch) {
                    message = field.dataset.stepMessage;
                }
                field.setCustomValidity(message);
                field.setAttribute("aria-invalid", String(Boolean(message)));
                const status = form.querySelector("[data-cycle-error]");
                if (status) {
                    status.textContent = message;
                    const descriptions = (field.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean);
                    if (!descriptions.includes(status.id)) descriptions.push(status.id);
                    field.setAttribute("aria-describedby", descriptions.join(" "));
                }
                if (message) valid = false;
            });
            if (cycleChoices) {
                const countField = form.querySelector("[data-online-cycles]");
                const requested = countField.value === "" && commitCount ? 0 : countField.valueAsNumber;
                const countIsValid = Number.isInteger(requested) && requested >= 0 && countField.validity.valid;
                if (countIsValid) lastCycleCount = requested;
                const count = lastCycleCount;
                let selected = cycleBoxes.filter(field => field.checked);
                // Editing can temporarily produce an empty or partial number.
                // Only a committed, valid count may discard existing selections.
                if (commitCount && countIsValid) {
                    selected.slice(count).forEach(field => { if (!fixedCycleDisabled.has(field)) field.checked = false; });
                }
                selected = cycleBoxes.filter(field => field.checked);
                cycleBoxes.forEach(function (field) {
                    const atLimit = !field.checked && (!countIsValid || selected.length >= count);
                    field.disabled = fixedCycleDisabled.has(field) || atLimit;
                    field.title = atLimit ? cycleChoices.dataset.limitMessage : "";
                    const label = field.closest("label");
                    if (label) label.classList.toggle("cycle-choice-at-limit", atLimit);
                });
                const status = cycleChoices.querySelector("[data-course-selection-count]");
                if (status) status.textContent = format(cycleChoices.dataset.selectionMessage, {selected: selected.length, count: count});
                if (!countIsValid || selected.length !== count) valid = false;
            }
            buttons.forEach(button => { button.disabled = fixedDisabled.has(button) || !valid; });
            return valid;
        }
        form.addEventListener("input", function () { update(); });
        form.addEventListener("change", function (event) { update(event.target.matches("[data-online-cycles]")); });
        form.querySelectorAll("[data-resource-clear]").forEach(function (button) {
            button.addEventListener("click", function () {
                button.closest("[data-resource-group]").querySelectorAll("[data-resource-choice]").forEach(choice => { choice.checked = false; });
                update();
            });
        });
        form.addEventListener("submit", function (event) {
            if (!update(true)) {
                event.preventDefault();
                const first = form.querySelector('[aria-invalid="true"]:not(:disabled)');
                if (first) first.focus();
            }
        });
        update();
    });
}());
