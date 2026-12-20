(function () {
  "use strict";

  const SESSION_KEY = "basic-menu-agent-session-id";
  const REQUEST_TIMEOUT_MS = 45000;
  const initialMessage = "Hello. I can help collect and validate your menu order. What would you like to arrange?";
  const workflowStages = [
    "order_type", "contact_type", "customer_name", "customer_email",
    "occasion", "event_date", "packs_count", "eating_time", "budget_per_pax",
    "billing_attention", "billing_phone", "billing_address", "billing_postal_code",
    "delivery_type", "delivery_date", "delivery_time_from",
    "delivery_address", "delivery_postal_code", "delivery_attention",
    "delivery_phone", "lift_available", "parking_available", "setup_required",
    "special_instruction", "menu_group", "menu", "dish", "addon", "complete"
  ];
  const sectionDefinitions = [
    { key: "customer", title: "Customer information", description: "Who the order is for", icon: "01" },
    { key: "billing", title: "Billing information", description: "Who the bill goes to, and where", icon: "02" },
    { key: "event", title: "Event & delivery details", description: "When and where it is needed", icon: "03" },
    { key: "menu", title: "Menu & dish selection", description: "Approved catalogue selections", icon: "04" },
    { key: "review", title: "Review & confirmation", description: "Readiness and submission status", icon: "05" }
  ];

  let sessionId = sessionStorage.getItem(SESSION_KEY) || createSessionId();
  let requestInProgress = false;
  let orderPayload = { order_state: {} };
  let lastUi = null;
  let lastReply = initialMessage;
  let lastVoice = initialMessage;
  let expandedSections = new Set(["customer"]);
  const manuallyExpanded = new Map();

  const history = document.getElementById("messageHistory");
  const form = document.getElementById("chatForm");
  const input = document.getElementById("messageInput");
  const sendButton = document.getElementById("sendButton");
  const loadingIndicator = document.getElementById("loadingIndicator");
  const requestError = document.getElementById("requestError");
  const newConversationButton = document.getElementById("newConversationButton");
  const trackerSections = document.getElementById("trackerSections");
  const quickAnswerWrap = document.getElementById("quickAnswerWrap");
  const quickAnswerSelect = document.getElementById("quickAnswerSelect");
  const quickReplies = document.getElementById("quickReplies");

  function createSessionId() {
    const id = window.crypto && window.crypto.randomUUID
      ? window.crypto.randomUUID()
      : "session-" + Date.now() + "-" + Math.random().toString(16).slice(2);
    sessionStorage.setItem(SESSION_KEY, id);
    return id;
  }

  function isNearBottom() {
    return history.scrollHeight - history.scrollTop - history.clientHeight < 96;
  }

  function scrollToLatest(force) {
    if (force || isNearBottom()) history.scrollTop = history.scrollHeight;
  }

  // ---------------------------------------------------------------------------------
  // Display blocks (`ui` field): cards, dish picker and small forms.
  // Presentation only: every button sends an ordinary chat message that the backend
  // validates exactly as if it had been typed.
  // ---------------------------------------------------------------------------------

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function button(text, className, onClick) {
    const node = el("button", "button " + className, text);
    node.type = "button";
    node.addEventListener("click", function () { if (!requestInProgress) onClick(); });
    return node;
  }

  // The cards and the picker show the lists, so the same lists are left out of the text bubble.
  // Only lines that repeat a card or belong to the dish list are removed; answers to questions stay.
  const LIST_LINE = /^(Let's choose the style of menu\.|Here are the menus in .*\.$|Suggested menu groups.*:$|Suggested menus.*:$|These menus suit .*:$|Also available:|…and \d+ more|Which (one|menu) would you like)/;
  const DISH_START = /^(A balanced set of|My suggestions|My current suggestions|Here are (a few|a few more) ideas|All dishes:|Selected so far:)/;
  const DISH_END = /^(Tell me which dishes|Anything else\?|Say "add the suggestions")/;

  function trimReply(text, ui) {
    if (!ui || ui.type === "form") return text;
    if (ui.type === "review") {  // keep what came before the review (e.g. "Added …"); the card has the rest
      return text.slice(0, text.indexOf("Here's your order. Please check it:")).trim();
    }
    const lines = text.split("\n");
    let kept;
    if (ui.type === "addon_picker") {  // keep the question and "Add-ons updated …"; the picker has the lists
      const cut = lines.findIndex(function (line, i) {
        return /:\s*$/.test(line.trim()) && (lines[i + 1] || "").trim().indexOf("• ") === 0;
      });
      kept = cut === -1 ? lines : lines.slice(0, cut);
    } else if (ui.type === "dish_picker") {
      let inList = false;
      kept = lines.filter(function (line) {
        const trimmed = line.trim();
        if (DISH_START.test(trimmed)) inList = true;
        const drop = inList || /^Still available:/.test(trimmed);
        if (DISH_END.test(trimmed)) inList = false;
        return !drop;
      });
    } else {
      const titles = ui.cards.map(function (card) { return card.value; });
      kept = lines.filter(function (line) {
        const trimmed = line.trim();
        if (LIST_LINE.test(trimmed)) return false;
        if (trimmed.indexOf("• ") !== 0) return true;
        const item = trimmed.slice(2);
        return !titles.some(function (title) { return item === title || item.indexOf(title + " — ") === 0; });
      });
    }
    return kept.join("\n").replace(/\n{3,}/g, "\n\n").trim();
  }

  function blockHead(title, subtitle) {
    const head = el("div", "ui-head");
    if (title) head.appendChild(el("strong", "ui-title", title));
    if (subtitle) head.appendChild(el("span", "ui-subtitle", subtitle));
    return head;
  }

  function searchBox(placeholder, onInput) {
    const box = el("input", "ui-search");
    box.type = "search";
    box.placeholder = placeholder;
    box.setAttribute("aria-label", placeholder);
    box.addEventListener("input", function () { onInput(box.value.trim().toLowerCase()); });
    return box;
  }

  function renderChoiceCards(ui) {
    const block = el("div", "ui-block choice-block");
    block.appendChild(blockHead(ui.title, ui.subtitle));
    const grid = el("div", "ui-cards");
    // only the suggested cards, all of them (no "Show more", no search, no "Recommended" badge);
    // each card says why it suits the order.
    ui.cards.forEach(function (card) {
      const item = el("article", "ui-card" + (card.available ? "" : " is-unavailable"));
      item.appendChild(el("strong", "ui-card-title", card.title));
      if (card.reason) item.appendChild(el("span", "ui-reason", card.reason));
      if (card.facts && card.facts.length) {
        const facts = el("div", "ui-facts");
        card.facts.forEach(function (fact) { facts.appendChild(el("span", "ui-fact", fact)); });
        item.appendChild(facts);
      }
      if (card.note) item.appendChild(el("span", "ui-note", card.note));
      const actions = el("div", "ui-card-actions");
      actions.appendChild(button("Choose", "button-primary button-small", function () { sendMessage(card.value); }));
      if (card.info) actions.appendChild(button(ui.level === "menu" ? "What's included?" : "See menus", "button-ghost button-small", function () { sendMessage(card.info); }));
      item.appendChild(actions);
      grid.appendChild(item);
    });
    block.appendChild(grid);
    return block;
  }

  function renderDishPicker(ui) {
    const block = el("div", "ui-block dish-picker");
    block.appendChild(blockHead(ui.title, ui.facts && ui.facts.length ? ui.facts.join(" · ") : ""));
    const preselect = ui.selected === 0;  // nothing chosen yet: start from the suggested set
    const boxes = [];
    const counter = el("span", "picker-count");
    const addButton = button("", "button-primary", submit);
    const chosenTitle = el("strong", "picker-chosen-title");
    const chosenList = el("div", "picker-chosen");
    function update() {
      const checkedBoxes = boxes.filter(function (b) { return b.input.checked; });
      const checked = checkedBoxes.length;
      counter.textContent = checked + (ui.target ? " of " + ui.target + " items" : " selected");
      counter.classList.toggle("is-over", Boolean(ui.target) && checked > ui.target);
      const changes = boxes.some(function (b) { return b.input.checked !== b.dish.selected; });
      addButton.disabled = !changes;
      addButton.textContent = ui.selected ? "Update my dishes" : "Add these " + checked + " dishes";
      chosenTitle.textContent = ui.selected ? "Your dishes" : (preselect && ui.suggested ? "Suggested set — change anything below" : "Your selection");
      chosenList.replaceChildren();
      if (!checked) chosenList.appendChild(el("span", "picker-empty", "Nothing chosen yet. Open a category below to pick dishes."));
      checkedBoxes.forEach(function (b) {
        const chip = el("span", "picker-chip", b.dish.label);
        const remove = el("button", "picker-chip-remove", "✕");
        remove.type = "button";
        remove.setAttribute("aria-label", "Remove " + b.dish.label);
        remove.addEventListener("click", function () { b.input.checked = false; update(); });
        chip.appendChild(remove);
        chosenList.appendChild(chip);
      });
      sections.forEach(function (sec) {
        const picked = sec.boxes.filter(function (b) { return b.input.checked; }).length;
        sec.count.textContent = picked ? picked + " chosen · " + sec.boxes.length : sec.boxes.length + " dishes";
      });
    }
    const toolbar = el("div", "picker-toolbar");
    toolbar.append(searchBox("Search dishes", function (value) {
      boxes.forEach(function (b) { b.row.hidden = Boolean(value) && b.dish.label.toLowerCase().indexOf(value) === -1; });
      sections.forEach(function (s) {
        s.node.hidden = s.rows.every(function (row) { return row.hidden; });
        if (value) s.node.open = true;
      });
    }));
    const chosen = el("div", "picker-chosen-wrap");
    chosen.append(chosenTitle, chosenList);
    block.append(chosen, el("strong", "picker-browse", "Browse all dishes by category"), toolbar);
    const sections = [];
    ui.sections.forEach(function (section) {
      const node = el("details", "picker-section");
      node.open = ui.sections.length === 1;
      const summary = el("summary", "", section.name);
      const count = el("span", "picker-section-count");
      summary.appendChild(count);
      node.appendChild(summary);
      const rows = [];
      const sectionBoxes = [];
      section.dishes.forEach(function (dish) {
        const row = el("label", "dish-row" + (dish.unique ? "" : " is-disabled"));
        const input = el("input");
        input.type = "checkbox";
        input.checked = dish.selected || (preselect && dish.suggested);
        input.disabled = !dish.unique;
        input.addEventListener("change", update);
        row.append(input, el("span", "dish-name", dish.label));
        if (dish.suggested) row.appendChild(el("span", "tag tag-suggested", "Suggested"));
        if (dish.extra) row.appendChild(el("span", "tag tag-extra", dish.extra));
        if (!dish.unique) row.title = "Two dishes share this name; please type the dish code instead.";
        node.appendChild(row);
        rows.push(row);
        const entry = { input: input, dish: dish, row: row };
        boxes.push(entry);
        sectionBoxes.push(entry);
      });
      sections.push({ node: node, rows: rows, boxes: sectionBoxes, count: count });
      block.appendChild(node);
    });
    async function submit() {
      const add = boxes.filter(function (b) { return b.input.checked && !b.dish.selected; }).map(function (b) { return b.dish.label; });
      const remove = boxes.filter(function (b) { return !b.input.checked && b.dish.selected; }).map(function (b) { return b.dish.label; });
      const suggested = boxes.filter(function (b) { return b.dish.suggested; }).map(function (b) { return b.dish.label; });
      if (remove.length) await sendMessage("Remove " + remove.join(", "));
      if (!add.length) return;
      const exactlySuggested = !ui.selected && add.length === suggested.length
        && add.every(function (label) { return suggested.indexOf(label) !== -1; });
      await sendMessage(exactlySuggested ? "Add the suggestions" : "Add " + add.join(", "));
    }
    const actions = el("div", "ui-actions picker-footer");
    actions.append(counter, addButton);
    if (ui.selected) actions.appendChild(button("Done — review my order", "button-ghost", function () { sendMessage("Done"); }));
    actions.appendChild(button("Show preview", "button-ghost", function () { sendMessage("Show preview"); }));
    if (ui.suggested) actions.appendChild(button("Other suggestions", "button-ghost", function () { sendMessage("Other suggestions"); }));
    block.appendChild(actions);
    update();
    return block;
  }

  // "20 March 2027": with the month name the year is never read as a guest count.
  const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
    "October", "November", "December"];
  function toMessageDate(value) {
    const parts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
    return parts ? Number(parts[3]) + " " + MONTHS[Number(parts[2]) - 1] + " " + parts[1] : value;
  }

  // A form answers several questions. Each value is sent as the plain answer to the question the
  // assistant is asking at that moment (exactly what the customer would type), one after another;
  // only the customer's summary and the last reply are shown. It stops as soon as a reply asks
  // something else, rejects a value or needs a confirmation.
  async function answerInTurn(plan) {
    let stage = stateFor().stage;
    let payload = null;
    const sent = {};
    while (plan.order.indexOf(stage) !== -1 && !sent[stage]) {
      const text = plan.answers[stage] || (plan.required[stage] ? "" : "Skip");
      if (!text) break;
      sent[stage] = true;
      payload = await postChat(text);
      orderPayload = payload;
      stage = payload.order_state && payload.order_state.stage;
    }
    return payload;
  }

  function fieldControl(field) {
    let control;
    if (field.input === "select") {
      control = el("select");
      const blank = el("option", "", field.required ? "Choose…" : "Not sure / skip");
      blank.value = "";
      control.appendChild(blank);
      (field.options || []).forEach(function (option) {
        const item = el("option", "", option);
        item.value = option;
        control.appendChild(item);
      });
    } else if (field.input === "textarea") {
      control = el("textarea");
      control.rows = 2;
    } else {
      control = el("input");
      control.type = field.input || "text";
      if (field.input === "number") { control.min = "1"; control.step = "1"; }
      if (field.input === "date") control.min = new Date().toISOString().slice(0, 10);
    }
    if (field.hint) control.placeholder = field.hint;
    control.id = "f-" + field.name + "-" + Date.now();
    return control;
  }

  // Mockup-style form (two columns, labels above, sub-headings, button on the right). Fields already answered
  // (`done`) stay in the card, filled in with the saved value; after every reply all cards are filled in again
  // from the order state (fillForms), so a card is complete even when its last answer moved on to another card.
  function renderForm(ui) {
    const block = el("form", "ui-block ui-form");
    block.noValidate = true;
    if (ui.title) block.appendChild(blockHead(ui.title, ui.hint));
    const progress = el("p", "f-progress");
    progress.hidden = true;
    if (ui.fields.length > 1) block.appendChild(progress);
    const grid = el("div", "fgrid");
    const items = [];
    const state = stateFor();
    ui.fields.forEach(function (field) {
      if (field.group) grid.appendChild(el("div", "sub-h", field.group));
      const wrap = el("div", "f" + (field.full || ui.fields.length === 1 ? " full" : "")
        + (field.done ? " is-done" : "") + (field.name === state.stage ? " is-current" : ""));
      if (field.done) {
        const value = present(state[field.name]) ? formatValue(state[field.name], field.name) : "Skipped";
        wrap.append(el("label", "", field.label), el("div", "f-done", value));
        grid.appendChild(wrap);
        items.push({ field: field, wrap: wrap, value: value, done: true });
        return;
      }
      const control = fieldControl(field);
      const labelNode = el("label", "", field.label);
      labelNode.htmlFor = control.id;
      const optional = el("span", "f-optional", "Optional");
      labelNode.appendChild(optional);
      wrap.append(labelNode, control);
      if (field.ideas && field.ideas.length) {
        const ideas = el("div", "ui-ideas");
        field.ideas.forEach(function (idea) {
          const chip = el("button", "quick-reply", idea);
          chip.type = "button";
          chip.addEventListener("click", function () { control.value = idea; control.focus(); });
          ideas.appendChild(chip);
        });
        wrap.appendChild(ideas);
      }
      grid.appendChild(wrap);
      items.push({ field: field, control: control, wrap: wrap, optional: optional });
    });
    block.appendChild(grid);
    const error = el("p", "f-error");
    error.hidden = true;
    const send = el("button", "button button-primary", ui.submit || "Send");
    send.type = "submit";
    const foot = el("div", "w-foot");
    foot.append(error, send);
    block.appendChild(foot);

    const open = items.filter(function (item) { return !item.done; });
    function choice(name) {
      const item = items.find(function (i) { return i.field.name === name; });
      return !item ? "" : (item.done ? item.value : item.control.value);
    }
    // `when`: one condition or a list of them (the delivery address shows only for "A different address")
    function shown(item) {
      const conditions = item.field.when ? [].concat(item.field.when) : [];
      return conditions.every(function (c) { return choice(c.field) === c.value; });
    }
    function required(item) {
      return !item.done && shown(item) && (item.field.required || (Boolean(item.field.required_when) && choice("delivery_type") === item.field.required_when));
    }
    function refresh() {
      items.forEach(function (item) {
        item.wrap.hidden = !shown(item);
        if (item.optional) item.optional.hidden = required(item);
      });
      grid.querySelectorAll(".sub-h").forEach(function (heading) {
        let next = heading.nextElementSibling;
        let visible = false;
        while (next && !next.classList.contains("sub-h")) { if (!next.hidden) visible = true; next = next.nextElementSibling; }
        heading.hidden = !visible;
      });
    }
    open.forEach(function (item) { item.control.addEventListener("change", refresh); });

    function showProgress() {
      const visible = items.filter(function (item) { return !item.wrap.hidden; });
      const answered = visible.filter(function (item) { return item.done; }).length;
      const complete = answered === visible.length;
      progress.hidden = !answered;
      progress.textContent = complete ? "✓ Complete" : answered + " of " + visible.length + " answered";
      block.classList.toggle("is-complete", complete);
    }
    refresh();
    showProgress();

    block.fillFrom = function (current) {
      const skipped = Array.isArray(current.skipped_fields) ? current.skipped_fields : [];
      items.forEach(function (item) {
        const name = item.field.answers || item.field.name;  // the address choice is filled by the address
        item.wrap.classList.toggle("is-current", name === current.stage);
        if (!present(current[name]) && skipped.indexOf(name) === -1) return;
        item.value = present(current[name]) ? formatValue(current[name], name) : "Skipped";
        if (item.field.answers) {
          const same = current.delivery_address === current.billing_address
            && current.delivery_postal_code === current.billing_postal_code;
          item.value = item.field.options[same ? 0 : 1];
        }
        item.done = true;
        item.wrap.classList.add("is-done");
        item.wrap.classList.remove("is-missing");
        item.wrap.replaceChildren(el("label", "", item.field.label), el("div", "f-done", item.value));
      });
      refresh();
      showProgress();
    };

    block.addEventListener("submit", function (event) {
      event.preventDefault();
      if (requestInProgress) return;
      const missing = open.filter(function (item) { return required(item) && !item.control.value.trim(); });
      items.forEach(function (item) { item.wrap.classList.toggle("is-missing", missing.indexOf(item) !== -1); });
      if (missing.length) {
        error.textContent = "Please fill in: " + missing.map(function (i) { return i.field.label; }).join(", ");
        error.hidden = false;
        missing[0].control.focus();
        return;
      }
      error.hidden = true;
      const plan = { order: [], answers: {}, required: {} };
      const lines = [];
      open.filter(shown).forEach(function (item) {
        const raw = item.control.value.trim();
        const text = item.field.input === "date" ? toMessageDate(raw) : raw;
        if (item.field.answers) {  // "Same as billing address" answers the delivery address; else its fields do
          if (text === item.field.options[0]) {
            plan.order.push(item.field.answers);
            plan.required[item.field.answers] = true;
            plan.answers[item.field.answers] = text;
            lines.push(item.field.message_label + ": " + text);
          }
          return;
        }
        plan.order.push(item.field.name);
        plan.required[item.field.name] = required(item);
        if (text) {
          plan.answers[item.field.name] = text;
          lines.push(item.field.message_label + ": " + text);
        }
      });
      if (!lines.length) return;
      // One field: send exactly what the customer would type. Several: answered question by question.
      if (open.length === 1) sendMessage(plan.answers[plan.order[0]]);
      else sendMessage(lines.join("\n"), plan);
    });
    return block;
  }

  // Add-ons: every item with its price and a quantity stepper. The changes go as one ordinary
  // message ("Add-ons:" then "2 x Name" per line; 0 removes), read by the backend like typed text.
  function renderAddonPicker(ui) {
    const block = el("div", "ui-block dish-picker addon-picker");
    block.appendChild(blockHead(ui.title, ui.facts && ui.facts.length ? ui.facts.join(" · ") : ""));
    const rows = [];
    const sections = [];
    const counter = el("span", "picker-count");
    const saveButton = button("", "button-primary", submit);
    function update() {
      const picked = rows.filter(function (r) { return r.value() > 0; }).length;
      counter.textContent = picked ? picked + " add-on" + (picked === 1 ? "" : "s") + " chosen" : "Nothing chosen yet";
      const below = rows.filter(function (r) { return r.value() > 0 && r.value() < r.item.min; }).length;
      if (below) counter.textContent = below + " below the minimum quantity";
      counter.classList.toggle("is-over", below > 0);
      const changes = rows.filter(function (r) { return r.value() !== r.item.quantity; });
      // below an item's minimum (from the catalogue's minQty): warn on the row and send nothing until fixed
      const invalid = rows.filter(function (r) { return r.check(); });
      saveButton.disabled = !changes.length || invalid.length > 0;
      saveButton.textContent = ui.chosen ? "Update add-ons" : "Add to my order";
      sections.forEach(function (sec) {
        const n = sec.rows.filter(function (r) { return r.value() > 0; }).length;
        sec.count.textContent = n ? n + " chosen · " + sec.rows.length : sec.rows.length + " items";
      });
    }
    const toolbar = el("div", "picker-toolbar");
    toolbar.append(searchBox("Search add-ons", function (value) {
      rows.forEach(function (r) { r.node.hidden = Boolean(value) && r.item.label.toLowerCase().indexOf(value) === -1; });
      sections.forEach(function (s) {
        s.node.hidden = s.rows.every(function (r) { return r.node.hidden; });
        if (value) s.node.open = true;
      });
    }));
    block.appendChild(toolbar);
    ui.sections.forEach(function (section) {
      const node = el("details", "picker-section");
      const summary = el("summary", "", section.name);
      const count = el("span", "picker-section-count");
      summary.appendChild(count);
      node.appendChild(summary);
      const sectionRows = [];
      section.items.forEach(function (item) {
        const row = el("div", "dish-row addon-row");
        const input = el("input", "addon-qty");
        input.type = "number";
        input.min = "0";
        input.max = "999";
        input.step = "1";
        input.value = String(item.quantity || 0);
        input.setAttribute("aria-label", "Quantity of " + item.label);
        function step(delta) {
          let next = Math.max(0, (parseInt(input.value, 10) || 0) + delta);
          if (delta > 0 && next > 0 && next < item.min) next = item.min;  // jump to the minimum
          if (delta < 0 && next > 0 && next < item.min) next = 0;
          input.value = String(next);
          update();
        }
        const minus = button("−", "button-ghost button-small", function () { step(-1); });
        const plus = button("+", "button-ghost button-small", function () { step(1); });
        minus.setAttribute("aria-label", "Fewer " + item.label);
        plus.setAttribute("aria-label", "More " + item.label);
        input.addEventListener("input", update);
        const stepper = el("span", "addon-stepper");
        stepper.append(minus, input, plus);
        row.append(el("span", "dish-name", item.label),
                   el("span", "tag " + (item.price === "Price on request" ? "tag-extra" : "tag-suggested"), item.price));
        if (item.min > 1) row.appendChild(el("span", "tag tag-min", "Min. qty " + item.min));
        row.appendChild(stepper);
        const hint = el("span", "addon-hint", "Minimum is " + item.min + " (or 0 to leave it out)");
        hint.hidden = true;
        row.appendChild(hint);
        node.appendChild(row);
        const entry = { node: row, item: item, value: function () { return Math.max(0, parseInt(input.value, 10) || 0); } };
        entry.check = function () {  // true while the quantity is above 0 but below the item's minimum
          const bad = entry.value() > 0 && entry.value() < item.min;
          row.classList.toggle("is-invalid", bad);
          hint.hidden = !bad;
          if (bad) node.open = true;
          return bad;
        };
        rows.push(entry);
        sectionRows.push(entry);
      });
      sections.push({ node: node, rows: sectionRows, count: count });
      block.appendChild(node);
    });
    function submit() {
      const lines = rows.filter(function (r) { return r.value() !== r.item.quantity; })
        .map(function (r) { return r.value() + " x " + r.item.label; });
      if (lines.length) sendMessage("Add-ons:\n" + lines.join("\n"));
    }
    const actions = el("div", "ui-actions picker-footer");
    actions.append(counter, saveButton);
    actions.appendChild(button(ui.chosen ? "Done — review my order" : "No add-ons — review my order", "button-ghost",
                               function () { sendMessage(ui.chosen ? "Done" : "No add-ons"); }));
    block.appendChild(actions);
    update();
    return block;
  }

  // The review text ("Customer" / "• Name: …" sections) laid out as a card; the text is the backend's.
  function renderReview(text, dishes, addons) {
    const start = text.indexOf("Here's your order. Please check it:");
    if (start === -1) return null;
    const block = el("div", "ui-block review-card");
    block.appendChild(blockHead("Please check your order", "Nothing is placed until you confirm."));
    const grid = el("div", "review-sections");
    text.slice(start).split(/\n\s*\n/).slice(1).forEach(function (chunk) {
      const lines = chunk.split("\n").filter(function (line) { return line.trim(); });
      if (lines.length < 2 || lines[0].indexOf("• ") === 0) return;
      const isPrice = lines[0] === "Price estimate";  // the price rows as a small bill
      const section = el("section", "review-section" + (isPrice ? " review-price" : ""));
      section.appendChild(el("strong", "review-section-title", lines[0]));
      const list = el("dl", "review-rows");
      lines.slice(1).forEach(function (line) {
        const item = line.replace(/^• /, "");
        const cut = item.indexOf(": ");
        const row = el("div", "review-row");
        const name = cut === -1 ? item : item.slice(0, cut);
        const value = el("dd", "", cut === -1 ? "" : item.slice(cut + 2));
        const listed = /^Dishes\b/.test(name) ? dishes : (/^Add-ons\b/.test(name) ? addons : []);
        if (listed.length) {
          value.textContent = "";
          const items = el("ul", "review-dishes");
          listed.forEach(function (dish) { items.appendChild(el("li", "", dish)); });
          value.appendChild(items);
        }
        if (isPrice && /^(Subtotal|Estimated total)/.test(name)) row.classList.add("is-total");
        row.append(el("dt", "", name), value);
        list.appendChild(row);
      });
      section.appendChild(list);
      grid.appendChild(section);
    });
    if (!grid.children.length) return null;
    block.appendChild(grid);
    const actions = el("div", "ui-actions");
    actions.appendChild(button("Confirm order", "button-primary", function () { sendMessage("Confirm"); }));
    actions.appendChild(button("Change something", "button-ghost", function () {
      input.placeholder = "Tell me what to change, e.g. \"change guests to 50\"";
      input.focus();
    }));
    block.appendChild(actions);
    return block;
  }

  function renderUi(ui, text) {
    if (!ui || typeof ui !== "object") return null;
    if (ui.type === "review") return renderReview(text || "", Array.isArray(ui.dishes) ? ui.dishes : [],
                                                  Array.isArray(ui.addons) ? ui.addons : []);
    if (ui.type === "addon_picker" && Array.isArray(ui.sections)) return renderAddonPicker(ui);
    if (ui.type === "choice_cards" && Array.isArray(ui.cards) && ui.cards.length) return renderChoiceCards(ui);
    if (ui.type === "dish_picker" && Array.isArray(ui.sections)) return renderDishPicker(ui);
    if (ui.type === "form" && Array.isArray(ui.fields) && ui.fields.length) return renderForm(ui);
    return null;
  }

  // Every form card shows what has been saved since it was drawn (its last answer, a later correction).
  function fillForms() {
    const current = stateFor();
    history.querySelectorAll(".ui-form").forEach(function (block) { if (block.fillFrom) block.fillFrom(current); });
  }

  // Only the latest block can be used; older ones stay visible but inactive.
  function retireBlocks() {
    history.querySelectorAll(".ui-block:not(.is-stale)").forEach(function (block) {
      block.classList.add("is-stale");
      block.querySelectorAll("button, input, select, textarea").forEach(function (control) { control.disabled = true; });
    });
  }

  function addMessage(role, text, ui) {
    const empty = history.querySelector(".empty-state");
    if (empty) empty.remove();
    if (role === "assistant") retireBlocks();
    const block = role === "assistant" ? renderUi(ui, text) : null;
    if (block) text = trimReply(text, ui);
    const stickToBottom = role === "user" || isNearBottom();
    const wrapper = document.createElement("article");
    wrapper.className = "message " + role + (block ? " has-ui" : "");
    wrapper.setAttribute("aria-label", role === "user" ? "Your message" : "Assistant message");

    const avatar = document.createElement("span");
    avatar.className = "message-avatar";
    avatar.setAttribute("aria-hidden", "true");
    avatar.textContent = role === "user" ? "You" : "✦";

    const content = document.createElement("div");
    content.className = "message-content";
    const meta = document.createElement("div");
    meta.className = "message-meta";
    const label = document.createElement("span");
    label.textContent = role === "user" ? "You" : "Order assistant";
    const time = document.createElement("time");
    time.dateTime = new Date().toISOString();
    time.textContent = new Intl.DateTimeFormat(undefined, {
      hour: "numeric",
      minute: "2-digit"
    }).format(new Date());
    meta.append(label, time);

    const bubble = document.createElement("div");
    bubble.className = "message-bubble";
    bubble.textContent = text;
    content.append(meta);
    if (text) content.append(bubble);
    if (block) content.append(block);
    if (role === "user") wrapper.append(content, avatar);
    else wrapper.append(avatar, content);
    history.appendChild(wrapper);
    window.requestAnimationFrame(function () { scrollToLatest(stickToBottom); });
  }

  function showEmptyState() {
    history.innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "empty-state";
    const inner = document.createElement("div");
    inner.className = "empty-state-inner";
    const mark = document.createElement("div");
    mark.className = "empty-state-mark";
    mark.setAttribute("aria-hidden", "true");
    mark.textContent = "✦";
    const title = document.createElement("strong");
    title.textContent = "Start a new order conversation";
    const body = document.createElement("p");
    body.textContent = "Tell me what you are arranging and I’ll guide you through the next detail.";
    inner.append(mark, title, body);
    empty.appendChild(inner);
    history.appendChild(empty);
  }

  function setLoading(isLoading) {
    requestInProgress = isLoading;
    sendButton.disabled = isLoading;
    input.disabled = isLoading;
    quickAnswerSelect.disabled = isLoading;
    quickReplies.querySelectorAll("button").forEach(function (chip) { chip.disabled = isLoading; });
    form.setAttribute("aria-busy", String(isLoading));
    loadingIndicator.hidden = !isLoading;
    sendButton.querySelector("span:first-child").textContent = isLoading ? "Sending" : "Send";
  }

  function setError(message) {
    requestError.textContent = message || "The assistant could not complete that request. Please try again.";
    requestError.hidden = !message;
  }

  function createSessionReset() {
    sessionId = createSessionId();
    orderPayload = { session_id: sessionId, order_state: {} };
    lastUi = null;
    lastReply = initialMessage;
    lastVoice = initialMessage;
    expandedSections = new Set(["customer"]);
    manuallyExpanded.clear();
    setError("");
    quickAnswerSelect.value = "";
    quickAnswerWrap.hidden = true;
    quickReplies.replaceChildren();
    quickReplies.hidden = true;
    document.getElementById("sessionIdValue").textContent = sessionId;
    showEmptyState();
    renderTracker();
    addMessage("assistant", initialMessage);
    input.focus();
  }

  function present(value) {
    return value !== null && value !== undefined && !(typeof value === "string" && value.trim() === "");
  }

  function formatDate(value) {
    if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
    const date = new Date(value + "T12:00:00Z");
    return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat(undefined, {
      day: "numeric", month: "long", year: "numeric"
    }).format(date);
  }

  function formatTime(value) {
    if (typeof value !== "string" || !/^\d{2}:\d{2}$/.test(value)) return value;
    const parts = value.split(":");
    const hours = Number(parts[0]);
    const minutes = parts[1];
    if (!Number.isInteger(hours) || hours > 23) return value;
    const suffix = hours >= 12 ? "PM" : "AM";
    const displayHour = hours % 12 || 12;
    return displayHour + ":" + minutes + " " + suffix;
  }

  function formatBudget(value) {
    const parts = value.split("-");
    if (parts.length !== 2) return "$" + value + " per guest";
    return (Number(parts[0]) === 0 ? "up to $" + parts[1] : "$" + parts[0] + " to $" + parts[1]) + " per guest";
  }

  function formatValue(value, field) {
    if (!present(value)) return "Not provided";
    if (typeof value === "boolean") return value ? "Yes" : "No";
    if (field === "event_date" || field === "delivery_date") return formatDate(String(value));
    if (field === "eating_time" || field === "delivery_time_from") return formatTime(String(value));
    if (field === "budget_per_pax") return formatBudget(String(value));
    const labels = {
      MENU: "Menu catering",
      PERSON: "Person",
      COMPANY: "Company",
      DELIVERY: "Delivery",
      SELF_COLLECT: "Self-collect"
    };
    return labels[String(value)] || String(value);
  }

  function recordLabel(record, fallback) {
    if (!record || typeof record !== "object") return fallback;
    return record.reference_label || record.name || record.reference_code || fallback;
  }

  function stateFor() {
    return orderPayload.order_state && typeof orderPayload.order_state === "object"
      ? orderPayload.order_state
      : {};
  }

  function missingFields() {
    const state = stateFor();
    const value = orderPayload.missing_fields || state.missing_fields || [];
    return Array.isArray(value) ? value.map(String) : [];
  }

  function hasSkipped(state, field) {
    return Array.isArray(state.skipped_fields) && state.skipped_fields.indexOf(field) !== -1;
  }

  function stageIndex(state) {
    const index = workflowStages.indexOf(state.stage);
    return index < 0 ? 0 : index;
  }

  function sectionForStage(stage) {
    if (["order_type", "contact_type", "customer_name", "customer_email"].indexOf(stage) !== -1) return "customer";
    if (["billing_attention", "billing_phone", "billing_address", "billing_postal_code"].indexOf(stage) !== -1) return "billing";
    if (["occasion", "event_date", "packs_count", "eating_time", "budget_per_pax", "delivery_date", "delivery_time_from", "delivery_type", "delivery_address", "delivery_postal_code", "delivery_attention", "delivery_phone", "lift_available", "parking_available", "setup_required", "special_instruction"].indexOf(stage) !== -1) return "event";
    if (["menu_group", "menu", "dish", "addon"].indexOf(stage) !== -1) return "menu";
    return "review";
  }

  function missingForSection(section) {
    const fields = missingFields().join(" ").toLowerCase();
    const terms = {
      customer: ["order type", "contact type", "customer name", "customer email"],
      billing: ["billing"],
      event: ["occasion", "event date", "guest count", "delivery"],
      menu: ["menu group", "menu", "dish"],
      review: []
    }[section] || [];
    return terms.some(function (term) { return fields.indexOf(term) !== -1; });
  }

  function sectionStatus(section) {
    const state = stateFor();
    const index = stageIndex(state);
    const stage = state.stage;
    const attention = missingForSection(section);
    if (section === "review") {
      if (state.order_status === "CONFIRMED") return "confirmed";
      if (stage === "complete" && missingFields().length) return "needs-attention";
      if (stage === "complete") return "in-progress";
      return index > 0 ? "pending" : "pending";
    }
    if (section === "customer") {
      const fields = ["order_type", "contact_type", "customer_name", "customer_email"];
      if (fields.every(function (field) { return present(state[field]); })) return "complete";
      if (attention) return "needs-attention";
      return sectionForStage(stage) === section ? "in-progress" : (index > 3 ? "needs-attention" : "pending");
    }
    if (section === "billing") {
      // every order; the phone is optional
      const fields = ["billing_attention", "billing_address", "billing_postal_code"];
      if (fields.every(function (field) { return present(state[field]); })) return "complete";
      if (attention) return "needs-attention";
      return sectionForStage(stage) === section ? "in-progress"
        : (index > workflowStages.indexOf("billing_postal_code") ? "needs-attention" : "pending");
    }
    if (section === "event") {
      const required = ["event_date", "packs_count", "eating_time", "delivery_type"];  //
      const deliveryReady = state.delivery_type !== "DELIVERY" || present(state.delivery_address);
      if (required.every(function (field) { return present(state[field]); }) && deliveryReady && index >= workflowStages.indexOf("menu_group")) return "complete";
      if (attention) return "needs-attention";
      return sectionForStage(stage) === section ? "in-progress" : (index > workflowStages.indexOf("special_instruction") ? "needs-attention" : "pending");
    }
    if (section === "menu") {
      if (!present(state.menu_group) || !present(state.menu)) {
        if (attention || index >= workflowStages.indexOf("menu_group")) return "needs-attention";
        return "pending";
      }
      if (["complete", "addon"].indexOf(stage) !== -1) return "complete";
      return sectionForStage(stage) === section ? "in-progress" : "pending";
    }
    return "pending";
  }

  function statusLabel(status) {
    return {
      confirmed: "Confirmed",
      complete: "Complete",
      "in-progress": "In progress",
      "needs-attention": "Needs attention",
      pending: "Pending"
    }[status] || "Pending";
  }

  function statusClass(status) {
    return status.replace(/[^a-z-]/g, "");
  }

  function fieldRow(label, value, field) {
    const row = document.createElement("div");
    row.className = "tracker-field";
    const term = document.createElement("dt");
    term.textContent = label;
    const detail = document.createElement("dd");
    detail.className = present(value) ? "value-present" : "value-missing";
    detail.textContent = formatValue(value, field);
    row.append(term, detail);
    return row;
  }

  function appendFields(container, fields, state) {
    const list = document.createElement("dl");
    list.className = "tracker-fields";
    fields.forEach(function (field) {
      const value = Object.prototype.hasOwnProperty.call(field, "value")
        ? field.value
        : state[field.key];
      list.appendChild(fieldRow(field.label, value, field.key));
    });
    container.appendChild(list);
  }

  function buildSectionContent(section, state) {
    const content = document.createElement("div");
    content.className = "tracker-panel";
    if (section === "customer") {
      appendFields(content, [
        { label: "Order type", key: "order_type" },
        { label: "Contact type", key: "contact_type" },
        { label: "Customer / company name", key: "customer_name" },
        { label: "Customer email", key: "customer_email" }
      ], state);
    } else if (section === "billing") {
      appendFields(content, [
        { label: "Billing attention", key: "billing_attention" },
        { label: "Billing phone", key: "billing_phone" },
        { label: "Billing address", key: "billing_address" },
        { label: "Billing postal code", key: "billing_postal_code" }
      ], state);
    } else if (section === "event") {
      appendFields(content, [
        { label: "Occasion", key: "occasion" },
        { label: "Event date", key: "event_date" },
        { label: "Guests / packs", key: "packs_count" },
        { label: "Eating time", key: "eating_time" },
        { label: "Budget per guest", key: "budget_per_pax" },
        { label: "Delivery date", key: "delivery_date" },
        { label: "Delivery start time", key: "delivery_time_from" },
        { label: "Delivery / collection", key: "delivery_type" },
        { label: "Delivery address", key: "delivery_address" },
        { label: "Postal code", key: "delivery_postal_code" },
        { label: "Delivery contact", key: "delivery_attention" },
        { label: "Delivery phone", key: "delivery_phone" },
        { label: "Lift available", key: "lift_available" },
        { label: "Parking available", key: "parking_available" },
        { label: "Setup required", key: "setup_required" },
        { label: "Special instructions", key: "special_instruction" }
      ], state);
    } else if (section === "menu") {
      const group = recordLabel(state.menu_group_record, state.menu_group);
      const menu = recordLabel(state.menu_record, state.menu);
      appendFields(content, [
        { label: "Menu group", key: "menu_group", value: group },
        { label: "Menu", key: "menu", value: menu }
      ].map(function (field) {
        return { label: field.label, key: field.key, value: field.value };
      }), state);
      const dishBlock = document.createElement("div");
      dishBlock.className = "dish-block";
      const dishHeading = document.createElement("div");
      dishHeading.className = "subsection-heading";
      const dishTitle = document.createElement("strong");
      dishTitle.textContent = "Selected dishes";
      const dishes = Array.isArray(state.dishes) ? state.dishes : [];
      const dishCount = document.createElement("span");
      dishCount.className = "count-pill";
      dishCount.textContent = String(dishes.length);
      dishHeading.append(dishTitle, dishCount);
      dishBlock.appendChild(dishHeading);
      if (!dishes.length) {
        const empty = document.createElement("p");
        empty.className = "tracker-empty";
        empty.textContent = "No dishes selected yet.";
        dishBlock.appendChild(empty);
      } else {
        const list = document.createElement("ul");
        list.className = "dish-list";
        dishes.forEach(function (dish) {
          const item = document.createElement("li");
          item.textContent = recordLabel(dish, "Approved dish");
          list.appendChild(item);
        });
        dishBlock.appendChild(list);
      }
      const addonRequests = Array.isArray(state.addon_review_requests) ? state.addon_review_requests : [];
      if (addonRequests.length) {
        const addons = document.createElement("div");
        addons.className = "unverified-note";
        addons.textContent = "Unverified add-on requests: " + addonRequests.join("; ");
        dishBlock.appendChild(addons);
      }
      content.appendChild(dishBlock);
    } else if (section === "review") {
      const status = state.order_status === "CONFIRMED" ? "Confirmed" : "Not confirmed";
      appendFields(content, [
        { label: "Current stage", key: "stage", value: formatStage(state.stage) },
        { label: "Collection status", key: "status", value: orderPayload.status || "incomplete" },
        { label: "Order status", key: "order_status", value: status }
      ].map(function (field) {
        return { label: field.label, key: field.key, value: field.value };
      }), state);
      const missing = missingFields();
      const missingBlock = document.createElement("div");
      missingBlock.className = "review-callout " + (missing.length ? "callout-warning" : "callout-neutral");
      const missingTitle = document.createElement("strong");
      missingTitle.textContent = missing.length ? "Missing mandatory information" : "Mandatory information check";
      const missingText = document.createElement("p");
      missingText.textContent = missing.length ? missing.join(", ") : "No missing fields are currently reported by the backend.";
      missingBlock.append(missingTitle, missingText);
      content.appendChild(missingBlock);
      if (state.catalogue_reconfirmation_required) {
        const catalogue = document.createElement("p");
        catalogue.className = "review-callout callout-warning";
        catalogue.textContent = "Catalogue details changed. Review and reconfirmation are required.";
        content.appendChild(catalogue);
      }
      if (state.order_status === "CONFIRMED" && present(state.fabric_order_id)) {
        content.appendChild(fieldRow("Confirmation ID", state.fabric_order_id, "fabric_order_id"));
      }
    }
    return content;
  }

  function formatStage(stage) {
    if (!present(stage)) return "Not started";
    return String(stage).replace(/_/g, " ").replace(/\b\w/g, function (letter) { return letter.toUpperCase(); });
  }

  function renderTracker() {
    const state = stateFor();
    const currentSection = sectionForStage(state.stage);
    if (currentSection && !manuallyExpanded.has(currentSection)) expandedSections.add(currentSection);
    document.getElementById("sessionIdValue").textContent = orderPayload.session_id || sessionId;
    const statuses = sectionDefinitions.map(function (definition) { return sectionStatus(definition.key); });
    const completed = statuses.filter(function (status) { return status === "complete" || status === "confirmed"; }).length;
    document.getElementById("progressSummary").textContent = completed + " of 5";
    trackerSections.replaceChildren();
    sectionDefinitions.forEach(function (definition, index) {
      const status = statuses[index];
      const section = document.createElement("section");
      section.className = "tracker-section status-" + statusClass(status);
      const headingId = "tracker-heading-" + definition.key;
      const panelId = "tracker-panel-" + definition.key;
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "tracker-toggle";
      toggle.setAttribute("aria-expanded", String(expandedSections.has(definition.key)));
      toggle.setAttribute("aria-controls", panelId);
      toggle.id = headingId;
      const icon = document.createElement("span");
      icon.className = "section-number";
      icon.textContent = definition.icon;
      const copy = document.createElement("span");
      copy.className = "section-copy";
      const title = document.createElement("strong");
      title.textContent = definition.title;
      const description = document.createElement("small");
      description.textContent = definition.description;
      copy.append(title, description);
      const badge = document.createElement("span");
      badge.className = "section-status badge-" + statusClass(status);
      badge.textContent = statusLabel(status);
      const chevron = document.createElement("span");
      chevron.className = "chevron";
      chevron.setAttribute("aria-hidden", "true");
      chevron.textContent = "⌄";
      toggle.append(icon, copy, badge, chevron);
      const panel = buildSectionContent(definition.key, state);
      panel.id = panelId;
      panel.setAttribute("role", "region");
      panel.setAttribute("aria-labelledby", headingId);
      panel.hidden = !expandedSections.has(definition.key);
      toggle.addEventListener("click", function () {
        const next = !expandedSections.has(definition.key);
        if (next) expandedSections.add(definition.key);
        else expandedSections.delete(definition.key);
        manuallyExpanded.set(definition.key, next);
        panel.hidden = !next;
        toggle.setAttribute("aria-expanded", String(next));
        section.classList.toggle("is-open", next);
      });
      section.classList.toggle("is-open", expandedSections.has(definition.key));
      section.append(toggle, panel);
      trackerSections.appendChild(section);
    });
  }

  function renderInputControl(control) {
    const options = control && Array.isArray(control.options)
      ? control.options.filter(function (option) {
        return typeof option === "string" && option.trim();
      })
      : [];
    quickAnswerSelect.replaceChildren();
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Choose an answer…";
    quickAnswerSelect.appendChild(placeholder);
    options.forEach(function (option) {
      const item = document.createElement("option");
      item.value = option;
      item.textContent = option;
      quickAnswerSelect.appendChild(item);
    });
    quickAnswerSelect.value = "";
    quickAnswerWrap.hidden = options.length === 0;
  }

  // Suggested answers from the backend (`quick_replies`); a click sends the text as a message.
  function renderQuickReplies(options) {
    const chips = Array.isArray(options)
      ? options.filter(function (option) { return typeof option === "string" && option.trim(); })
      : [];
    quickReplies.replaceChildren();
    chips.forEach(function (option) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "quick-reply";
      chip.textContent = option;
      chip.addEventListener("click", function () {
        if (requestInProgress) return;
        quickReplies.hidden = true;
        sendMessage(option);
      });
      quickReplies.appendChild(chip);
    });
    quickReplies.hidden = chips.length === 0;
    // Chips replace the dropdown whenever the backend sends quick replies.
    if (chips.length) quickAnswerWrap.hidden = true;
  }

  function updateOrderPanel(payload) {
    orderPayload = payload || { order_state: {} };
    renderTracker();
    renderInputControl(orderPayload.input_control);
    // The cards and the dish picker carry their own buttons; chips stay for forms and plain questions.
    const ui = orderPayload.ui;
    const ownButtons = ui && (ui.type === "choice_cards" || ui.type === "dish_picker" || ui.type === "review");
    renderQuickReplies(ownButtons ? [] : orderPayload.quick_replies);
  }

  async function postChat(message) {
    const controller = new AbortController();
    const timeoutId = window.setTimeout(function () { controller.abort(); }, REQUEST_TIMEOUT_MS);
    try {
      const response = await fetch("/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ session_id: sessionId, message: message }),
        signal: controller.signal
      });
      let payload = {};
      try { payload = await response.json(); } catch (_error) { payload = {}; }
      if (!response.ok) {
        throw new Error(payload.detail || "The assistant could not process your message.");
      }
      return payload;
    } finally {
      window.clearTimeout(timeoutId);
    }
  }

  // Voice (static/voice.js) listens to these to speak each reply, whether it was said, typed or clicked.
  function announce(name, detail) {
    document.dispatchEvent(new CustomEvent("menu-agent:" + name, { detail: detail }));
  }

  async function sendMessage(message, plan) {
    addMessage("user", message);
    setError("");
    setLoading(true);
    announce("sending", {});
    let spoken = "";
    let voice = "";            // what a voice call says (the backend's voice_reply)
    let confirmed = false;  // this reply placed the order (a voice call then hangs up, static/voice.js)
    try {
      const payload = (plan && await answerInTurn(plan)) || await postChat(message);
      if (payload.session_recovery === "restored") {
        addMessage("assistant", "Your saved conversation was restored. We’ll continue from where you left off.");
      }
      spoken = payload.reply || "I’m ready to help with the next order detail.";
      voice = payload.voice_reply || "";
      confirmed = payload.order_persistence === "saved";
      if (payload.new_session_id) {
        // "Start a new order": the server opened a fresh conversation.
        // When this message already ran there (an order that was set aside), its order is kept as answered.
        sessionId = payload.new_session_id;
        try { sessionStorage.setItem(SESSION_KEY, sessionId); } catch (_error) { /* storage is optional */ }
        if (payload.session_id !== sessionId) {
          orderPayload = { session_id: sessionId, order_state: {} };
          payload.session_id = sessionId;
          payload.order_state = {};
          payload.ui = null;
        }
        document.getElementById("sessionIdValue").textContent = sessionId;
      }
      lastUi = payload.ui || null;
      updateOrderPanel(payload);  // first: a form fills its answered fields from this order state
      addMessage("assistant", spoken, payload.ui);
      fillForms();
    } catch (error) {
      const messageText = error.name === "AbortError"
        ? "The assistant took too long to respond. Your draft was not changed. Please try again."
        : error.message === "This conversation session could not be resumed. Please start a new conversation."
          ? error.message
          : "I couldn’t reach the order assistant. Your draft was not changed. Please try again.";
      spoken = messageText;
      addMessage("assistant", messageText);
      setError("Request failed. Check the connection and try again.");
    } finally {
      setLoading(false);
      input.focus();
      lastReply = spoken || lastReply;
      lastVoice = voice || spoken || lastVoice;
      announce("reply", { text: spoken, voice: voice, confirmed: confirmed });
    }
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    const typedMessage = input.value.trim();
    const selectedAnswer = quickAnswerSelect.value.trim();
    if (typedMessage && selectedAnswer) {
      setError("Choose either the typed message or the quick answer before sending; the typed message was kept.");
      input.focus();
      return;
    }
    const message = typedMessage || selectedAnswer;
    if (!message || requestInProgress) return;
    input.value = "";
    sendMessage(message);
  });

  input.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      form.requestSubmit();
    }
  });

  newConversationButton.addEventListener("click", function () {
    if (requestInProgress) return;
    createSessionReset();
  });

  window.menuAgentChat = {
    send: function (message) { if (!requestInProgress) sendMessage(message); },
    busy: function () { return requestInProgress; },
    stage: function () { return (orderPayload.order_state || {}).stage || null; },
    ui: function () { return lastUi; },
    lastReply: function () { return lastReply; },
    lastVoice: function () { return lastVoice; },
    notice: function (text) { addMessage("assistant", text); }
  };

  document.getElementById("sessionIdValue").textContent = sessionId;
  showEmptyState();
  renderTracker();
  renderInputControl(null);
  addMessage("assistant", initialMessage);
})();
