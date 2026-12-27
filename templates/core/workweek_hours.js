/* Preview only: the server validates and saves the actual adjustment atomically. */
(function () {
  "use strict";
  function hundredths(value) {
    const match = /^([+-]?)(\d*)(?:\.(\d{1,2}))?$/.exec(value.trim());
    if (!match || (!match[2] && !match[3])) return null;
    const amount = Number(match[2] || 0) * 100 + Number((match[3] || "").padEnd(2, "0"));
    return Number.isSafeInteger(amount) ? (match[1] === "-" ? -amount : amount) : null;
  }
  function display(amount) { return (amount / 100).toFixed(2); }
  function attach(form) {
    const fields = ["service_date", "category", "hours", "note"].map(name => form.elements.namedItem(name));
    const [date, category, hours] = fields;
    const unknown = form.elements.namedItem("undated_rate");
    const amount = form.querySelector("#correction-amount");
    const prices = amount && JSON.parse(form.querySelector("#correction-prices").textContent);
    const current = hundredths(form.dataset.currentHours);
    if (current === null) return;
    const primary = form.querySelector("#confirm-hours");
    const secondary = form.querySelector("#save-hours-only");
    const change = form.querySelector("#hours-change");
    const result = form.querySelector("#hours-result");
    const guidance = form.querySelector("#hours-guidance");
    function update() {
      const entered = Boolean(unknown?.value) || fields.some(field => field.value.trim() || field.validity.badInput);
      const delta = entered ? hundredths(hours.value) : 0;
      let problem = "";
      if (entered) {
        if (date.value && unknown?.value) problem = "Clear the date to use Day unknown.";
        else if (!unknown?.value && (!date.value || !date.validity.valid)) problem = "Choose a service date within this week.";
        else if (!category.value.trim() || !category.validity.valid) problem = "Enter a category for the change.";
        else if (delta === null || Math.abs(delta) > 999999 || !hours.validity.valid) problem = "Enter a change in hours with at most two decimal places (for example, -2).";
        else if (!fields[3].validity.valid) problem = "Check the note before saving.";
        else if (current + delta < 0) problem = "The change cannot leave this week with fewer than zero hours.";
      }
      change.textContent = delta === null ? "—" : (delta > 0 ? "+" : "") + display(delta);
      result.textContent = delta === null || current + delta < 0 ? "—" : display(current + delta);
      if (amount) {
        const price = prices[date.value || unknown.value];
        amount.textContent = "";
        if (price && !problem && entered) {
          const cents = (BigInt(Math.abs(delta)) * BigInt(price) + 50n) / 100n;
          const value = String(cents / 100n) + "." + String(cents % 100n).padStart(2, "0");
          amount.textContent = "Estimated billing change " + (delta < 0 ? "−" : "+") + "$" + value +
            " at $" + display(price) + "/hour. Review the draft before billing.";
        }
      }
      primary.disabled = Boolean(problem);
      secondary.disabled = !entered || Boolean(problem);
      primary.textContent = problem ? "Finish the change before confirming" : entered
        ? "Save changes and confirm " + display(current + delta) + " hours"
        : "Confirm " + display(current) + " hours";
      guidance.textContent = problem || (entered
        ? "This change is not saved yet. The main button saves it and confirms the new total together."
        : "No unsaved change. Confirm the current hours, or enter an adjustment above.");
      return !problem;
    }
    form.addEventListener("input", update);
    form.addEventListener("change", update);
    form.addEventListener("submit", event => { if (!update()) event.preventDefault(); });
    update();
  }
  if (typeof module !== "undefined") module.exports = { hundredths, attach };
  if (typeof document !== "undefined") {
    const form = document.getElementById("week-hours-form");
    if (form) attach(form);
  }
}());
