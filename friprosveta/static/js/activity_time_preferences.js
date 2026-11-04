/* Each activity editor is an independent form; native selects also work without JS. */
(function () {
    "use strict";
    function initializeGrid(grid) {
        const choices = Array.from(grid.querySelectorAll(".activity-time-choice"));
        const status = grid.querySelector("[data-preference-counts]");
        const error = grid.querySelector("[data-preference-error]");
        let valid = true;
        function update() {
            const counts = {HATE: 0, WANT: 0};
            choices.forEach(function (choice) {
                const cell = choice.closest("[data-activity-time-cell]");
                cell.dataset.level = choice.value;
                const label = choice.options[choice.selectedIndex].textContent;
                const ownChoice = cell.querySelector("[data-own-choice]");
                if (ownChoice) {
                    ownChoice.textContent = choice.value ? label : "";
                    ownChoice.hidden = !choice.value;
                }
                cell.setAttribute("aria-label", (choice.getAttribute("aria-label") || choice.name) + ": " + label);
                if (Object.prototype.hasOwnProperty.call(counts, choice.value)) counts[choice.value] += 1;
            });
            status.textContent = counts.HATE + "/" + grid.dataset.maxHate + " · " + counts.WANT + "/" + grid.dataset.maxWant;
            const overHate = counts.HATE > Number(grid.dataset.maxHate);
            const overWant = counts.WANT > Number(grid.dataset.maxWant);
            valid = !overHate && !overWant;
            status.dataset.overLimit = String(!valid);
            if (error) error.textContent = overHate ? grid.dataset.limitHate : overWant ? grid.dataset.limitWant : "";
            grid.querySelectorAll('button[type="submit"], input[type="submit"]').forEach(button => { button.disabled = !valid; });
        }
        choices.forEach(function (choice) { choice.addEventListener("change", update); });
        grid.addEventListener("submit", function (event) {
            update();
            if (!valid) {
                event.preventDefault();
                if (error) error.focus();
            }
        });
        update();
    }
    document.querySelectorAll("[data-activity-time-grid]").forEach(initializeGrid);
}());
