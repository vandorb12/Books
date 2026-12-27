// M10-005 / M10-007 progressive enhancement only. Every filter, period, view,
// day, return, editor Save and editor Cancel control is a plain GET link or a
// plain POST form that works without JavaScript: the week review page, the
// queue and the ordinary review flow are all reachable and unchanged. What
// follows adds the running total preview, the Escape cancel, and the
// Save / Discard / Keep editing offer for in-app navigation while the week
// editor holds unsaved changes. An explicit Cancel or Escape is a clean leave
// and is never interrupted by a prompt; a legitimate save is likewise not a
// "leave". Only a browser-controlled exit (reload, back button, tab or window
// close) with changes still unsaved uses the native warning. Nothing here
// authorizes anything: the server re-checks eligibility, the revision and every
// day before it writes.
(function () {
  var filters = document.querySelector(".cal-filters");
  var editor = document.getElementById("week-editor");

  if (!editor) {
    // M10-005 behaviour, unchanged when no editor is open. The server applies
    // the same client/engagement rule independently, so this is convenience.
    if (!filters) return;
    var client = filters.querySelector("select[name=client]");
    var engagement = filters.querySelector("select[name=engagement]");
    if (client) {
      client.addEventListener("change", function () {
        if (engagement) engagement.value = "";
        filters.submit();
      });
    }
    if (engagement) engagement.addEventListener("change", function () { filters.submit(); });
    return;
  }

  var rows = Array.prototype.slice.call(editor.querySelectorAll(".cal-editrow"));
  var total = document.getElementById("cal-entered-total");
  var dialog = document.getElementById("cal-leave");
  var cancel = editor.querySelector(".cal-cancel");
  var firstHours = rows.length ? rows[0].querySelector("input[type=number]") : null;
  var pending = null;
  // Set when the owner chose the leave themselves (Cancel, Escape, Discard) or
  // submitted the form: those are not an interrupted exit, so the native
  // "leave this page?" warning must not fire on them.
  var leaving = false;

  function textFields(row) {
    return Array.prototype.slice.call(row.querySelectorAll("input[type=text]"));
  }
  function hoursInput(row) {
    return row.querySelector("input[type=number]");
  }
  function isChanged(row) {
    var input = hoursInput(row);
    return !!input && (!input.validity.valid || Number(input.value) !== Number(row.dataset.saved));
  }
  function dirty() {
    return rows.some(function (row) {
      if (isChanged(row)) return true;
      return textFields(row).some(function (field) { return field.value.trim() !== ""; });
    });
  }

  // Display only. The saved total and the recorded differences come from the
  // server's exact decimals (core.daily_entry), never from this preview.
  function update() {
    var cents = 0;
    var complete = true;
    rows.forEach(function (row) {
      var input = hoursInput(row);
      if (!input) return;
      var value = Number(input.value);
      var changed = isChanged(row);
      row.classList.toggle("changed", changed);
      var why = row.querySelector(".cal-editwhy");
      if (why) {
        why.hidden = !(changed || row.querySelector(".errorlist")
          || textFields(row).some(function (field) { return field.value !== ""; }));
      }
      if (!input.validity.valid) complete = false;
      cents += Number.isNaN(value) ? 0 : Math.round(value * 100);
    });
    if (total) total.textContent = complete ? (cents / 100).toFixed(2) + " h" : "Check daily hours";
  }
  rows.forEach(function (row) {
    row.addEventListener("input", update);
  });
  update();

  function openDialog(target) {
    if (!dialog) return;
    pending = target;
    dialog.showModal();
    var save = document.getElementById("cal-leave-save");
    if (save) save.focus();
  }
  function closeDialog() {
    if (pending && pending.type === "filters") filters.reset();
    if (dialog) dialog.close();
    pending = null;
    if (firstHours) firstHours.focus();
  }

  function leaveTo(target) {
    if (!target) return;
    leaving = true;   // the owner chose this leave through the offer
    if (target.type === "filters") { if (filters) filters.submit(); return; }
    window.location.href = target.value;
  }
  function saveThenLeave() {
    var url = pending.type === "filters" ? new URL(filters.action) : new URL(pending.value, location.href);
    if (pending.type === "filters") url.search = new URLSearchParams(new FormData(filters));
    if (url.origin === location.origin) {
      var field = document.createElement("input");
      field.type = "hidden";
      field.name = "leave_for";
      field.value = url.pathname + url.search + url.hash;
      editor.appendChild(field);
    }
    dialog.close();
    pending = null;
    if (editor.requestSubmit) editor.requestSubmit(); else editor.submit();
  }

  if (dialog) {
    document.getElementById("cal-leave-save").addEventListener("click", saveThenLeave);
    document.getElementById("cal-leave-discard").addEventListener("click", function () {
      var target = pending;
      pending = null;
      dialog.close();
      leaveTo(target);
    });
    document.getElementById("cal-leave-keep").addEventListener("click", closeDialog);
  }

  function guarded(target) {
    if (dirty()) { openDialog(target); return true; }
    return false;
  }

  // In-app navigation while the editor holds changes.
  document.addEventListener("click", function (event) {
    if (event.defaultPrevented || event.button !== 0) return;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (dialog && dialog.open) return;
    var link = event.target.closest ? event.target.closest("a[href]") : null;
    if (!link || link === cancel) return;
    var href = link.getAttribute("href");
    if (!href || href.charAt(0) === "#" || link.target || link.hasAttribute("download")) return;
    if (link.getAttribute("href").toLowerCase().indexOf("javascript:") === 0) return;
    if (!dirty()) return;
    event.preventDefault();
    openDialog({ type: "url", value: href });
  });

  if (filters) {
    var client = filters.querySelector("select[name=client]");
    var engagement = filters.querySelector("select[name=engagement]");
    if (client) {
      client.addEventListener("change", function () {
        if (engagement) engagement.value = "";
        if (!guarded({ type: "filters" })) filters.submit();
      });
    }
    if (engagement) {
      engagement.addEventListener("change", function () {
        if (!guarded({ type: "filters" })) filters.submit();
      });
    }
    filters.addEventListener("submit", function (event) {
      if (guarded({ type: "filters" })) event.preventDefault();
    });
  }

  // An explicit Cancel is a clean leave: the week stays exactly as saved, and
  // the browser is not asked to confirm leaving for it.
  if (cancel) {
    cancel.addEventListener("click", function () { leaving = true; });
  }
  // Saving is a normal POST. It is not an interrupted exit either.
  editor.addEventListener("submit", function () { leaving = true; });

  // Escape leaves a clean edit: the cancel link, with no prompt. While the Help
  // panel is open, Escape belongs to that panel — closing help must not throw
  // the owner out of the editor with hours they have not saved.
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    if (dialog && dialog.open) { event.preventDefault(); closeDialog(); return; }
    var help = document.getElementById("week-panel");
    if (help && help.open) return;
    if (cancel) {
      leaving = true;
      window.location.href = cancel.getAttribute("href");
    }
  });

  // Where the browser controls the exit, use the browser's own warning.
  window.addEventListener("beforeunload", function (event) {
    if (leaving || !dirty()) return;
    event.preventDefault();
    event.returnValue = "";
  });

  // Focus restore: the first field that needs a correction, otherwise the
  // first day of the editor the owner just opened.
  var problem = editor.querySelector(".errorlist");
  if (problem) {
    var field = problem.parentElement.querySelector("input");
    if (field) field.focus();
  } else if (firstHours) {
    firstHours.focus();
  }
})();
