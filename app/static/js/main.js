(function () {
  // Live clock
  const clockEl = document.getElementById("clock");
  function tickClock() {
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    clockEl.textContent = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
  }
  tickClock();
  setInterval(tickClock, 1000);

  // Native window controls (frameless pywebview window - see run.py's
  // _WindowApi). Absent entirely in a regular browser tab (dev server),
  // so every call here is guarded on window.pywebview actually existing.
  const minimizeBtn = document.getElementById("win-btn-minimize");
  const closeBtn = document.getElementById("win-btn-close");
  const titlebar = document.getElementById("app-titlebar");
  if (minimizeBtn) {
    minimizeBtn.addEventListener("click", () => window.pywebview && window.pywebview.api.minimize());
  }
  if (closeBtn) {
    closeBtn.addEventListener("click", () => window.pywebview && window.pywebview.api.close());
  }
  if (titlebar) {
    titlebar.addEventListener("dblclick", (e) => {
      if (e.target === titlebar && window.pywebview) window.pywebview.api.toggle_maximize();
    });
  }

  // Sidebar navigation switching (for the client-side placeholder views only)
  const navItems = document.querySelectorAll(".nav-item[data-target]");
  const bottomButtons = document.querySelectorAll(".bottom-btn[data-target]");
  const views = document.querySelectorAll(".view[data-view]");

  function showView(id) {
    views.forEach((v) => (v.hidden = v.dataset.view !== id));
    navItems.forEach((n) => n.classList.toggle("active", n.dataset.target === id));
  }

  navItems.forEach((btn) => btn.addEventListener("click", () => showView(btn.dataset.target)));
  bottomButtons.forEach((btn) =>
    btn.addEventListener("click", () => {
      if (document.getElementById(`view-${btn.dataset.target}`)) {
        showView(btn.dataset.target);
      }
    })
  );

  // Generic slick range sliders (session length, bed count, prep/cool time, ...)
  document.querySelectorAll(".range-input").forEach((input) => {
    const valueEl = document.getElementById(input.dataset.valueTarget);
    const suffix = input.dataset.suffix || "";
    const update = () => {
      const value = Number(input.value);
      const min = Number(input.min);
      const max = Number(input.max);
      const pct = max > min ? ((value - min) / (max - min)) * 100 : 0;
      input.style.setProperty("--fill", `${pct}%`);
      const shown = input.dataset.decimals ? value.toFixed(Number(input.dataset.decimals)) : value;
      if (valueEl) valueEl.textContent = `${shown}${suffix}`;
    };
    input.addEventListener("input", update);
    update();
  });

  // Drum picker: a scroll-snap vertical wheel, replacing the plain-text
  // value badge on prep-min/cool-min (data-drum="true")
  // with a spinnable one. It's a second, more precise way to set the
  // same underlying range input that dragging the slider or clicking a
  // tick mark already do - all three stay in sync purely through the
  // input's own native "input" event, so neither this nor the tick
  // handler below needs to know about price recompute, fill %, or any
  // other listener already attached elsewhere (a cash-due
  // recompute, for one) - dispatching that event is enough for all of
  // it to just happen, same as if the slider had been dragged by hand.
  const DRUM_ROW_H = 28;
  const drumResyncFns = [];

  function initDrumPicker(input) {
    const valueEl = document.getElementById(input.dataset.valueTarget);
    if (!valueEl) return null;
    const min = Number(input.min);
    const max = Number(input.max);

    const viewport = document.createElement("div");
    viewport.className = "drum-picker__viewport";
    // One tab stop for the whole drum, not one per value - 35 stops to
    // tab past just to get from session length to the Start button would
    // make keyboard use worse, not better. Arrow keys (wired below) are
    // the actual keyboard interaction once it's focused, same as a
    // native <input type="range">, so it's marked up as the nearest ARIA
    // equivalent for a discrete value picker.
    viewport.tabIndex = 0;
    viewport.setAttribute("role", "spinbutton");
    viewport.setAttribute("aria-valuemin", String(min));
    viewport.setAttribute("aria-valuemax", String(max));
    const fieldLabel = input.closest(".slider-field")?.querySelector(".slider-field__label");
    if (fieldLabel) viewport.setAttribute("aria-label", fieldLabel.textContent.trim());
    const list = document.createElement("div");
    list.className = "drum-picker__list";
    for (let v = min; v <= max; v++) {
      const item = document.createElement("button");
      item.type = "button";
      item.tabIndex = -1; // reachable by click/touch only - see viewport.tabIndex above
      item.className = "drum-picker__item";
      item.textContent = String(v);
      item.dataset.value = String(v);
      list.appendChild(item);
    }
    viewport.appendChild(list);
    const highlight = document.createElement("div");
    highlight.className = "drum-picker__highlight";
    viewport.appendChild(highlight);
    const container = document.createElement("div");
    container.className = "drum-picker";
    container.appendChild(viewport);
    valueEl.replaceWith(container);

    let syncingFromInput = false;
    let settleTimer = null;

    function setActiveItem(value) {
      list.querySelectorAll(".drum-picker__item--active").forEach((el) => {
        el.classList.remove("drum-picker__item--active");
      });
      const item = list.querySelector(`[data-value="${value}"]`);
      if (item) item.classList.add("drum-picker__item--active");
      viewport.setAttribute("aria-valuenow", String(value));
    }

    function scrollToValue(value, smooth) {
      const clamped = Math.max(min, Math.min(max, Math.round(value)));
      viewport.scrollTo({ top: (clamped - min) * DRUM_ROW_H, behavior: smooth ? "smooth" : "auto" });
      setActiveItem(clamped);
    }

    function valueFromScroll() {
      const idx = Math.round(viewport.scrollTop / DRUM_ROW_H);
      return min + Math.max(0, Math.min(max - min, idx));
    }

    viewport.addEventListener("scroll", () => {
      if (syncingFromInput) return;
      clearTimeout(settleTimer);
      settleTimer = setTimeout(() => {
        const value = valueFromScroll();
        setActiveItem(value);
        if (Number(input.value) !== value) {
          input.value = String(value);
          input.dispatchEvent(new Event("input", { bubbles: true }));
        }
      }, 120);
    });

    list.addEventListener("click", (evt) => {
      const item = evt.target.closest(".drum-picker__item");
      if (!item) return;
      scrollToValue(Number(item.dataset.value), true);
    });

    viewport.addEventListener("keydown", (evt) => {
      // A native <input> submits its form on Enter; a plain div (what
      // the drum's viewport is, for scroll-snap) never does, no matter
      // its tabIndex - has to be wired up by hand to match.
      // requestSubmit() (not submit()) so it goes through the normal
      // submit button rather than bypassing it, same end result as
      // clicking "Старт на сесията" (or "Запази настройките" for the
      // prep/cool drums, which live in the settings form instead) by hand.
      if (evt.key === "Enter") {
        evt.preventDefault();
        viewport.closest("form")?.requestSubmit();
        return;
      }
      if (evt.key !== "ArrowUp" && evt.key !== "ArrowDown") return;
      evt.preventDefault();
      // Same "set .value, dispatch a real input event" path as a tick
      // click (below) or dragging the native slider - the input's own
      // "input" listener (above) is what actually moves the drum, via an
      // instant (non-smooth) scroll. Driving the scroll directly from
      // here instead, smoothly, raced against rapid repeated key presses:
      // a smooth scroll fires many intermediate "scroll" events, each
      // resetting that listener's settle timer, so a quick burst of
      // arrow presses could leave it never settling - and therefore
      // never actually reaching input.value - at all.
      const delta = evt.key === "ArrowUp" ? -1 : 1;
      const clamped = Math.max(min, Math.min(max, Number(input.value) + delta));
      if (clamped !== Number(input.value)) {
        input.value = String(clamped);
        input.dispatchEvent(new Event("input", { bubbles: true }));
      }
    });

    input.addEventListener("input", () => {
      syncingFromInput = true;
      scrollToValue(Number(input.value), false);
      clearTimeout(settleTimer);
      settleTimer = setTimeout(() => { syncingFromInput = false; }, 150);
    });

    const resync = () => scrollToValue(Number(input.value), false);
    drumResyncFns.push(resync);
    resync();
    return viewport;
  }

  document.querySelectorAll('.range-input[data-drum="true"]').forEach(initDrumPicker);

  // Session length: the right half of a clock face, 0 at the top to 30 at the
  // bottom, so every minute is where it is on a real clock. Like the drums
  // above, it only sets the (hidden) range input and follows its "input"
  // event. The whole face is the target: only the angle from the centre
  // counts, so clicking or dragging further out is more precise, not a miss.
  const DIAL_MINUTES = 30;

  function initTimeDial(input, face) {
    const min = Number(input.min);
    const max = Number(input.max);
    const base = Number(input.dataset.baseMin || "0"); // already paid, when adding minutes
    const HUB = { x: 22, y: 172 };
    const RADIUS = 160;
    const at = (minute, radius) => {
      const angle = (minute / DIAL_MINUTES) * Math.PI;
      return { x: HUB.x + radius * Math.sin(angle), y: HUB.y - radius * Math.cos(angle) };
    };
    const sector = (from, to) => {
      const a = at(from, RADIUS);
      const b = at(to, RADIUS);
      return `M${HUB.x},${HUB.y} L${a.x},${a.y} A${RADIUS},${RADIUS} 0 0 1 ${b.x},${b.y} Z`;
    };

    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 190 344");
    svg.setAttribute("aria-hidden", "true");
    const add = (tag, className, attrs = {}) => {
      const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
      el.setAttribute("class", className);
      Object.entries(attrs).forEach(([name, value]) => el.setAttribute(name, value));
      svg.appendChild(el);
      return el;
    };
    add("path", "time-dial__plate", { d: sector(0, DIAL_MINUTES) });
    if (base) add("path", "time-dial__base", { d: sector(0, base) });
    const fill = add("path", "time-dial__fill");
    for (let minute = 0; minute <= DIAL_MINUTES; minute++) {
      const major = minute % 5 === 0;
      const outer = at(minute, RADIUS - 5);
      const inner = at(minute, RADIUS - (major ? 20 : 13));
      add("line", `time-dial__tick${major ? " time-dial__tick--major" : ""}`,
        { x1: inner.x, y1: inner.y, x2: outer.x, y2: outer.y });
      if (major) {
        const pos = at(minute, RADIUS - 36);
        // The first and last numbers would be cut by the straight edge.
        const x = minute % DIAL_MINUTES === 0 ? pos.x + 6 : pos.x;
        add("text", "time-dial__number", { x, y: pos.y }).textContent = String(minute);
      }
    }
    const hand = add("line", "time-dial__hand", { x1: HUB.x, y1: HUB.y });
    const knob = add("circle", "time-dial__knob", { r: 10 });
    add("circle", "time-dial__hub", { cx: HUB.x, cy: HUB.y, r: 8 });
    const hint = add("line", "time-dial__hint", { x1: HUB.x, y1: HUB.y });
    const hintBubble = add("circle", "time-dial__hint-bubble", { r: 16 });
    const hintText = add("text", "time-dial__hint-text");
    face.appendChild(svg);

    const clamp = (minute) => Math.max(min, Math.min(max, minute));

    function render() {
      const value = Number(input.value);
      fill.setAttribute("d", sector(base, value));
      const tip = at(value, RADIUS - 14);
      const handEnd = at(value, RADIUS - 54); // short of the numbers
      hand.setAttribute("x2", handEnd.x);
      hand.setAttribute("y2", handEnd.y);
      knob.setAttribute("cx", tip.x);
      knob.setAttribute("cy", tip.y);
      face.setAttribute("aria-valuenow", String(value));
      face.setAttribute("aria-valuetext", `${value} мин`);
    }

    function setValue(minute) {
      const value = clamp(minute);
      if (value === Number(input.value)) return;
      input.value = String(value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }

    function minuteAt(evt) {
      const box = svg.getBoundingClientRect();
      const scale = 190 / box.width;
      const dx = (evt.clientX - box.left) * scale - HUB.x;
      const dy = (evt.clientY - box.top) * scale - HUB.y;
      // Left of the straight edge means the nearer end.
      const angle = dx <= 0 ? (dy < 0 ? 0 : Math.PI) : Math.atan2(dx, -dy);
      return clamp(Math.round((angle / Math.PI) * DIAL_MINUTES));
    }

    function showHint(minute) {
      svg.classList.toggle("time-dial--hint", minute !== null);
      if (minute === null) return;
      const tip = at(minute, RADIUS - 5);
      const pos = at(minute, 84);
      hint.setAttribute("x2", tip.x);
      hint.setAttribute("y2", tip.y);
      hintBubble.setAttribute("cx", pos.x);
      hintBubble.setAttribute("cy", pos.y);
      hintText.setAttribute("x", pos.x);
      hintText.setAttribute("y", pos.y);
      hintText.textContent = String(minute);
    }

    let dragging = false;
    svg.addEventListener("pointerdown", (evt) => {
      if (evt.button !== 0) return;
      evt.preventDefault(); // no text selection while dragging
      face.focus();
      dragging = true;
      svg.setPointerCapture(evt.pointerId);
      setValue(minuteAt(evt));
      showHint(minuteAt(evt));
    });
    svg.addEventListener("pointermove", (evt) => {
      const minute = minuteAt(evt);
      if (dragging) setValue(minute);
      showHint(minute);
    });
    const endDrag = (evt) => {
      dragging = false;
      if (evt.pointerType !== "mouse") showHint(null);
    };
    svg.addEventListener("pointerup", endDrag);
    svg.addEventListener("pointercancel", endDrag);
    svg.addEventListener("pointerleave", () => { if (!dragging) showHint(null); });

    face.addEventListener("keydown", (evt) => {
      // Enter submits, as on the drums.
      if (evt.key === "Enter") {
        evt.preventDefault();
        face.closest("form")?.requestSubmit();
        return;
      }
      // Down and right move the hand clockwise, the way it looks on the face.
      const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1, PageDown: 5, PageUp: -5 }[evt.key];
      if (!step) return;
      evt.preventDefault();
      setValue(Number(input.value) + step);
    });
    face.parentElement.querySelectorAll("[data-step]").forEach((btn) => {
      btn.addEventListener("click", () => setValue(Number(input.value) + Number(btn.dataset.step)));
    });

    input.addEventListener("input", render);
    render();
  }

  // Keyboard flow for starting a session: Tab reaches a bed card on the main
  // screen and Enter opens it - landing here, on session length, is the next
  // natural step, so its dial has the focus when the page opens.
  const sessionDial = document.getElementById("session-length-dial");
  if (sessionDial) {
    initTimeDial(document.getElementById("session-length"), sessionDial);
    sessionDial.focus({ preventScroll: true });
  }

  // Clicking a tick-mark number jumps the slider straight there - same
  // "set .value, dispatch a real input event" approach as the drum
  // picker above, so it's automatically in sync with both. Not a tab
  // stop of its own (see drum items above, same reasoning) - the drum's
  // arrow keys already reach every value a tick would jump to.
  document.querySelectorAll(".slider-field__tick[data-for]").forEach((tick) => {
    tick.tabIndex = -1;
    const input = document.getElementById(tick.dataset.for);
    if (!input) return;
    tick.addEventListener("click", () => {
      input.value = tick.dataset.value;
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  });

  // Settings panel toggle on the bed detail page - settings and the
  // operate section (bed illustration + session start/stop controls) are
  // mutually exclusive views of the same bed, not stacked together: the
  // settings form already repeats the bed's name/model as editable fields,
  // so showing both at once just doubles that information and forces
  // scrolling to reach the rest of the settings.
  const settingsToggle = document.getElementById("settings-toggle");
  const settingsPanel = document.getElementById("bed-settings-panel");
  const operateSection = document.getElementById("bed-operate-section");
  if (settingsToggle && settingsPanel) {
    settingsToggle.addEventListener("click", () => {
      const willOpen = settingsPanel.hidden;
      settingsPanel.hidden = !willOpen;
      if (operateSection) operateSection.hidden = willOpen;
      settingsToggle.setAttribute("aria-expanded", String(willOpen));
      settingsToggle.classList.toggle("settings-toggle--open", willOpen);
      // prep-min/cool-min's drum pickers were initialized while this
      // panel was hidden (display:none) - scrolling a hidden element
      // doesn't reliably stick, so re-apply their position now that it
      // actually has layout.
      if (willOpen) drumResyncFns.forEach((fn) => fn());
    });
  }

  // Phase-aware countdown: preparation -> active tanning -> cooling.
  // startCardTicker is reusable so the main-screen poll below can restart a
  // card's ticker with fresh numbers whenever the server reports something
  // the local countdown couldn't have known on its own (a locally-started
  // session, a locally-pressed Stop, a corrected duration, ...), without
  // needing a page reload to get there.
  const STAGE_ORDER = ["prep", "active", "cooling"];
  const STAGE_LABELS = { prep: "Подготовка", active: "В сесия", cooling: "Охлаждане" };
  // Stop's behavior mirrors the controller's own physical button: during
  // active it only moves into cooling (the bed needs to cool down, not cut
  // off abruptly), so the label should say that rather than "Stop session"
  // - pressing it again once cooling is the second chance that actually ends it.
  const STOP_LABELS = { prep: "Спри сесията", active: "Спри и охлади", cooling: "Прекрати сесията" };
  const LINK_STATUS_LABELS = {
    online: "Връзка с контролера: активна",
    offline: "Няма връзка с контролера",
    unknown: "Връзката с контролера още не е проверена",
  };

  function startCardTicker(el, { onFinish } = {}) {
    if (el._tickerTimer) {
      clearInterval(el._tickerTimer);
      el._tickerTimer = null;
    }

    const remainingText = el.querySelector(".remaining-text");
    const fill = el.querySelector(".progress-fill");
    const badge = el.querySelector(".status-badge");
    const skipPrepBtn = el.querySelector("#skip-prep-btn");
    const stopBtn = el.querySelector("#stop-btn");
    const stopBtnLabel = stopBtn ? stopBtn.querySelector("span") : null;
    const stopHint = el.querySelector("#stop-hint");

    const durations = {
      prep: parseFloat(el.dataset.prepMin || "0"),
      active: parseFloat(el.dataset.activeMin || "0"),
      cooling: parseFloat(el.dataset.coolMin || "0"),
    };
    let stage = el.dataset.stage;
    // Exact seconds when the server sent them - starting from a rounded
    // minute put the countdown up to half a minute ahead of the controller.
    let remainingSec = el.dataset.remainingSec !== undefined
      ? parseFloat(el.dataset.remainingSec)
      : parseFloat(el.dataset.remainingMin || "0") * 60;

    function applyStageClasses() {
      el.classList.remove("phase-prep", "phase-active", "phase-cooling");
      el.classList.add(`phase-${stage}`);
      if (badge) {
        badge.classList.remove("status-badge--prep", "status-badge--active", "status-badge--cooling");
        badge.classList.add(`status-badge--${stage}`);
        badge.textContent = STAGE_LABELS[stage];
      }
      if (skipPrepBtn) {
        skipPrepBtn.disabled = stage !== "prep";
      }
      if (stopBtnLabel) {
        stopBtnLabel.textContent = STOP_LABELS[stage];
      }
      if (stopHint) {
        stopHint.hidden = !(stage === "active" && durations.cooling > 0);
      }
      // Minutes can be added until the tanning ends - take the controls away
      // once the bed is cooling.
      if (stage === "cooling" && !el.classList.contains("bed-card")) {
        ["extend-toggle", "extend-panel", "main-time-line"].forEach((id) => {
          const node = document.getElementById(id);
          if (node) node.hidden = true;
        });
        el.classList.remove("status-panel--extending");
      }
    }

    function render() {
      if (remainingText) {
        // Whole minutes left, as on the controller's display (models.remaining_label).
        const left = Math.max(0, remainingSec);
        remainingText.textContent = left >= 60 ? `Остават ${Math.floor(left / 60)} мин` : "Остават под 1 мин";
      }
      if (fill) {
        const totalStageSec = (durations[stage] || 0) * 60;
        const pct = totalStageSec > 0
          ? Math.max(0, Math.min(100, ((totalStageSec - remainingSec) / totalStageSec) * 100))
          : 100;
        fill.style.width = `${pct}%`;
      }
    }

    applyStageClasses();
    render();

    el._tickerTimer = setInterval(() => {
      remainingSec -= 1;
      if (remainingSec <= 0) {
        let nextIndex = STAGE_ORDER.indexOf(stage) + 1;
        while (nextIndex < STAGE_ORDER.length && durations[STAGE_ORDER[nextIndex]] <= 0) {
          nextIndex += 1;
        }
        if (nextIndex >= STAGE_ORDER.length) {
          clearInterval(el._tickerTimer);
          el._tickerTimer = null;
          remainingSec = 0;
          render();
          el.classList.remove("js-countdown");
          if (onFinish) onFinish();
          return;
        }
        stage = STAGE_ORDER[nextIndex];
        remainingSec = durations[stage] * 60;
        applyStageClasses();
      }
      render();
    }, 1000);
  }

  document.querySelectorAll(".js-countdown").forEach((el) => {
    const isIndexCard = el.classList.contains("bed-card");
    startCardTicker(el, {
      // The bed detail page has no live-patch system of its own - reload to
      // pick up the now-idle controls. An index card just needs to look
      // idle; the poll below will confirm (or correct) it within seconds.
      onFinish: isIndexCard
        ? () => {
            el.classList.remove("phase-prep", "phase-active", "phase-cooling");
            const footer = el.querySelector(".bed-card__footer");
            if (footer) footer.hidden = true;
          }
        : () => setTimeout(() => window.location.reload(), 600),
    });
  });

  // A barcode scanner types the card number and then Enter into whatever has
  // the focus. This collects a number typed outside any text field and hands
  // it to onScan, so its Enter never reaches a focused drum, button or link.
  function captureCardScans(onScan, isActive = () => true) {
    const SCAN_GAP_MS = 1000;
    let scanned = "";
    let lastKeyAt = 0;
    let handledAt = -Infinity;
    let busy = false;

    document.addEventListener("keydown", async (evt) => {
      const now = performance.now();
      if (evt.key === "Enter" && (busy || now - handledAt < SCAN_GAP_MS)) {
        // A second Enter from the same scan must not start or dismiss anything.
        evt.preventDefault();
        evt.stopPropagation();
        return;
      }
      if (evt.ctrlKey || evt.altKey || evt.metaKey) return;
      if (evt.target.closest("input:not([type=range]), select, textarea, dialog")) return;
      if (!isActive()) return;
      if (now - lastKeyAt > SCAN_GAP_MS) scanned = "";
      if (evt.key === "Enter" && scanned) {
        evt.preventDefault();
        evt.stopPropagation();
        const number = scanned;
        scanned = "";
        busy = true;
        try {
          await onScan(number);
        } finally {
          busy = false;
          handledAt = performance.now();
        }
      } else if (evt.key.length === 1 && evt.key !== " ") {
        scanned += evt.key;
        lastKeyAt = now;
      }
    }, true);
  }

  // Card refill forms (data-refill: a barcode card's page, the Cards page's
  // chip card panel). The credit starts at the card type's full amount and
  // may be lowered; the cash due follows at the type's own rate, and the
  // confirmation spells out exactly that. data-card-label names the card -
  // for a chip card it's set when the card is read.
  function initRefillForm(form) {
    const select = form.elements.recharge_option_id;
    if (!select.options.length) return; // no card types yet
    const credit = form.elements.credit_amount;
    const cashEl = form.querySelector("[data-refill-cash]");
    const option = () => select.options[select.selectedIndex];
    const cashDue = () => {
      const full = parseFloat(option().dataset.virtualAmount);
      const price = parseFloat(option().dataset.cashPrice);
      const amount = parseFloat(credit.value || "0");
      return amount >= full ? price : Math.round((amount * price / full) * 100) / 100;
    };
    function update() {
      const cash = cashDue();
      if (cashEl) cashEl.textContent = `(плаща ${cash.toFixed(2)} €)`;
      form.dataset.confirm =
        `Презареждате ${form.dataset.cardLabel || "картата"} с ${parseFloat(credit.value || "0").toFixed(2)} € ` +
        `срещу ${cash.toFixed(2)} € в брой. Продължавате ли?`;
    }
    select.addEventListener("change", () => {
      const full = parseFloat(option().dataset.virtualAmount);
      credit.max = String(full);
      credit.value = full.toFixed(2); // a new type starts at its full credit
      update();
    });
    credit.addEventListener("input", update);
    form.addEventListener("refill-label", update);
    update();
  }
  document.querySelectorAll("form[data-refill]").forEach(initRefillForm);

  // Main screen live refresh: the controllers have their own physical
  // buttons, so a session can be set/started/stopped directly on a unit
  // with no PC involved at all. Poll the lightweight status endpoint often
  // and patch only the cards that actually changed, rather than reloading
  // the whole page on a timer - a full reload every few seconds would be
  // its own kind of annoying. A fetch() to our own server is cheap, so this
  // can run often; the real cost (talking to hardware) is throttled
  // server-side instead (see models.py), adaptively, based on how long
  // that actually takes - so this just needs to ask frequently and let the
  // server decide how fresh an answer it can afford to give.
  const bedGrid = document.querySelector(".bed-grid");
  if (bedGrid) {
    const STATUS_POLL_MS = 1000;
    const DRIFT_TOLERANCE_MIN = 1;

    function applyBedState(card, bed) {
      const footer = card.querySelector(".bed-card__footer");
      const nowRunning = bed.status === "running";

      if (nowRunning) {
        card.classList.add("js-countdown");
        card.dataset.stage = bed.stage;
        card.dataset.remainingMin = bed.remaining_min;
        card.dataset.remainingSec = bed.remaining_sec;
        card.dataset.prepMin = bed.prep_min_session;
        card.dataset.activeMin = bed.active_min_session;
        card.dataset.coolMin = bed.cool_min_session;
        card.dataset.mainKnown = bed.main_known ? "1" : "0";
        const mainTime = card.querySelector(".bed-card__main-time");
        if (mainTime) mainTime.textContent = `${bed.active_min_session} мин`;
        if (footer) footer.hidden = false;
        startCardTicker(card, {
          onFinish: () => {
            card.classList.remove("phase-prep", "phase-active", "phase-cooling");
            if (footer) footer.hidden = true;
          },
        });
      } else {
        if (card._tickerTimer) {
          clearInterval(card._tickerTimer);
          card._tickerTimer = null;
        }
        card.classList.remove("js-countdown", "phase-prep", "phase-active", "phase-cooling");
        delete card.dataset.stage;
        if (footer) footer.hidden = true;
      }
    }

    async function pollStatus() {
      let data;
      try {
        const res = await fetch("/api/status");
        if (!res.ok) return;
        data = await res.json();
      } catch (err) {
        return; // transient network hiccup - just try again next tick
      }
      (data.beds || []).forEach((bed) => {
        const card = bedGrid.querySelector(`.bed-card[data-bed-id="${bed.id}"]`);
        if (!card) return;
        const currentStage = card.dataset.stage || null;
        const currentRemaining = Number(card.dataset.remainingMin || 0);
        const newStage = bed.status === "running" ? bed.stage : null;
        const stageChanged = currentStage !== newStage;
        const driftedTooFar = Math.abs(currentRemaining - (bed.remaining_min || 0)) > DRIFT_TOLERANCE_MIN;
        // Minutes added while preparing change neither the stage nor the
        // remaining preparation time, only the main time shown on the card.
        const mainTimeChanged = newStage !== null && Number(card.dataset.activeMin) !== bed.active_min_session;
        // Only touch a card when something meaningful actually changed -
        // most polls should be visually silent, letting the local ticker
        // keep counting smoothly rather than fighting it every 3 seconds.
        if (stageChanged || driftedTooFar || mainTimeChanged) {
          applyBedState(card, bed);
        }
        // The link dot updates every poll regardless - whether a real
        // bed's controller is answering can change independently of
        // session state (it can go offline mid-session, too), and a
        // demo bed never has one to begin with (bed.link_status is null).
        const dot = card.querySelector(".link-dot");
        if (dot && bed.link_status) {
          dot.className = `link-dot link-dot--${bed.link_status}`;
          dot.title = LINK_STATUS_LABELS[bed.link_status] || "";
        }
      });
    }

    setInterval(pollStatus, STATUS_POLL_MS);
  }

  // Main screen: scanning a barcode card or inserting a chip card opens it.
  if (bedGrid) {
    const cardNotice = document.getElementById("main-card-notice");
    const showCardNotice = (text) => {
      cardNotice.hidden = !text;
      document.getElementById("main-card-notice-text").textContent = text;
    };

    const MIN_FALLBACK_LENGTH = 4;
    captureCardScans(async (number) => {
      showCardNotice("");
      if (bedGrid.dataset.barcodeCards === "0") {
        showCardNotice("Студиото работи само с чип карти.");
        return;
      }
      try {
        const search = async (params) => {
          const res = await fetch(`/api/cards/search?include_returned=1&${params}`);
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          return (await res.json()).cards;
        };
        const exact = await search(`number=${encodeURIComponent(number)}`);
        if (exact.length) {
          window.location.href = `/cards/${exact[0].id}`;
          return;
        }
        // Not that exact barcode: some scanners send it a little differently
        // (letter case, a leading zero, ...). Search the way the Cards page
        // does - only opening a card, never charging one, so it's safe here.
        // A few stray keys plus Enter mustn't jump away, hence the minimum.
        const similar = number.length >= MIN_FALLBACK_LENGTH
          ? await search(`q=${encodeURIComponent(number)}`) : [];
        if (similar.length === 1) window.location.href = `/cards/${similar[0].id}`;
        else if (similar.length > 1) window.location.href = `/cards?q=${encodeURIComponent(number)}`;
        else showCardNotice(`Няма карта с номер ${number}.`);
      } catch (err) {
        showCardNotice("Картата не може да бъде проверена - опитайте отново.");
      }
    });

    // Only a card inserted while this screen is open counts: whatever is in
    // the reader when it opens (e.g. left there after starting a session) is
    // the baseline, or it would never be possible to stay here.
    let seenToken = null;
    let readFailures = 0;
    async function watchChipReader() {
      let delay = 1000;
      try {
        if (!document.hidden) {
          const res = await fetch("/api/chipcard/status");
          const status = await res.json();
          if (status.state === "no_reader") delay = 5000;
          if (seenToken === null || status.state !== "present") {
            seenToken = status.token;
            readFailures = 0;
          } else if (status.token !== seenToken) {
            const data = await (await fetch("/api/chipcard/read")).json();
            readFailures += 1; // a card still sliding in can fail the first read
            if (data.ok && data.known) {
              seenToken = status.token; // in case "back" returns to this very page
              window.location.href = "/cards?chip_refresh=1#chip-card-panel";
            } else if (data.ok || readFailures >= 3) {
              seenToken = status.token;
              readFailures = 0;
              showCardNotice(data.ok ? "Чип картата не е в базата данни." : data.error || "Грешка при четене на чип картата.");
            }
          }
        }
      } catch (err) {
        delay = 5000; // transient network hiccup
      }
      setTimeout(watchChipReader, delay);
    }
    if (bedGrid.dataset.chipCards === "1") watchChipReader();
  }

  // Right-click menu of a bed card on the main screen. What's offered depends
  // on the card's phase class, which the ticker and the poll above keep
  // current. Everything runs right away, except adding minutes: that needs a
  // payment, so it opens the session card.
  const bedMenu = document.getElementById("bed-menu");
  if (bedGrid && bedMenu) {
    const menuItems = Array.from(bedMenu.querySelectorAll("[data-action]"));
    const enabledItems = () => menuItems.filter((item) => !item.disabled);
    let menuCard = null;

    const phaseOf = (card) => STAGE_ORDER.find((s) => card.classList.contains(`phase-${s}`)) || null;

    function closeBedMenu() {
      if (bedMenu.hidden) return;
      const hadFocus = bedMenu.contains(document.activeElement);
      bedMenu.hidden = true;
      if (hadFocus && menuCard) menuCard.focus();
    }

    bedGrid.addEventListener("contextmenu", (evt) => {
      const card = evt.target.closest(".bed-card");
      if (!card) return;
      evt.preventDefault();
      menuCard = card;
      const phase = phaseOf(card);
      const enabled = {
        test: !phase,
        start: phase === "prep",
        stop: Boolean(phase),
        extend: (phase === "prep" || phase === "active") && card.dataset.mainKnown === "1",
      };
      menuItems.forEach((item) => (item.disabled = !enabled[item.dataset.action]));
      document.getElementById("bed-menu-title").textContent = card.querySelector("h3").textContent;
      bedMenu.hidden = false;
      // The menu key (no mouse position) opens it on the card itself.
      const rect = card.getBoundingClientRect();
      const x = evt.clientX || rect.left + 20;
      const y = evt.clientY || rect.top + 20;
      bedMenu.style.left = `${Math.max(8, Math.min(x, window.innerWidth - bedMenu.offsetWidth - 8))}px`;
      bedMenu.style.top = `${Math.max(8, Math.min(y, window.innerHeight - bedMenu.offsetHeight - 8))}px`;
      enabledItems()[0].focus();
    });

    bedMenu.addEventListener("submit", (evt) => {
      const action = evt.submitter.dataset.action;
      if (action === "extend") {
        evt.preventDefault();
        window.location.href = `${menuCard.href}#extend`;
        return;
      }
      const path = action === "start" ? "skip-prep" : action;
      bedMenu.action = `${menuCard.getAttribute("href")}/${path}`;
      closeBedMenu();
    });

    bedMenu.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape") closeBedMenu();
      if (evt.key !== "ArrowDown" && evt.key !== "ArrowUp") return;
      evt.preventDefault();
      const items = enabledItems();
      const step = evt.key === "ArrowDown" ? 1 : -1;
      items[(items.indexOf(document.activeElement) + step + items.length) % items.length].focus();
    });
    bedMenu.addEventListener("contextmenu", (evt) => evt.preventDefault());
    document.addEventListener("pointerdown", (evt) => {
      if (!bedMenu.contains(evt.target)) closeBedMenu();
    });
    window.addEventListener("blur", closeBedMenu);
    window.addEventListener("resize", closeBedMenu);
    document.addEventListener("scroll", closeBedMenu, true);
  }

  // Controller address: a plain number input is the field that actually
  // gets submitted, so an address can always be typed directly (e.g. the
  // controller is known but currently unpowered, so it won't answer a
  // scan). The select next to it is just a convenience picker - scanning
  // the serial bus (0-14) fills it with whatever responds, and choosing an
  // option there copies the value into the real input.
  const controllerInput = document.getElementById("controller-address");
  const controllerPicker = document.getElementById("controller-address-picker");
  const controllerScanBtn = document.getElementById("controller-scan-btn");
  if (controllerInput && controllerPicker) {
    const realGroup = document.getElementById("controller-real-group") || controllerPicker;
    let scanned = false;
    let scanning = false;

    const setBusy = (busy) => {
      scanning = busy;
      controllerPicker.disabled = busy;
      if (controllerScanBtn) {
        controllerScanBtn.disabled = busy;
        controllerScanBtn.classList.toggle("controller-scan-btn--busy", busy);
      }
    };

    controllerPicker.addEventListener("change", () => {
      if (controllerPicker.value !== "") {
        controllerInput.value = controllerPicker.value;
      }
      controllerPicker.selectedIndex = 0;
    });

    const HW_STATUS_LABELS_BG = { free: "свободен", working: "активен", cooling: "охлаждане", waiting: "подготовка" };

    const runScan = async () => {
      if (scanning) return;
      scanned = true;
      setBusy(true);

      const placeholder = document.createElement("option");
      placeholder.textContent = "Сканиране на шината… (няколко секунди)";
      placeholder.disabled = true;
      realGroup.appendChild(placeholder);

      try {
        const res = await fetch(controllerPicker.dataset.scanUrl);
        const data = await res.json();
        placeholder.remove();

        if (!res.ok) {
          const errOpt = document.createElement("option");
          errOpt.textContent = `Сканирането пропадна: ${data.error || res.statusText}`;
          errOpt.disabled = true;
          realGroup.appendChild(errOpt);
        } else if (!data.controllers || data.controllers.length === 0) {
          const noneOpt = document.createElement("option");
          noneOpt.textContent = "Няма отговорили контролери";
          noneOpt.disabled = true;
          realGroup.appendChild(noneOpt);
        } else {
          data.controllers.forEach((ctrl) => {
            if (realGroup.querySelector(`option[value="${ctrl.address}"]`)) return;
            const opt = document.createElement("option");
            opt.value = ctrl.address;
            let label = `Адрес ${ctrl.address} — ${HW_STATUS_LABELS_BG[ctrl.status] || ctrl.status}`;
            if (ctrl.remaining_min) label += ` (${ctrl.remaining_min} мин)`;
            if (ctrl.in_use_by_bed_id) {
              label += ` · вече се използва от солариум №${ctrl.in_use_by_bed_id}`;
              opt.disabled = true;
            }
            opt.textContent = label;
            realGroup.appendChild(opt);
          });
        }
      } catch (err) {
        placeholder.remove();
        const errOpt = document.createElement("option");
        errOpt.textContent = "Сканирането пропадна: мрежова грешка";
        errOpt.disabled = true;
        realGroup.appendChild(errOpt);
      } finally {
        setBusy(false);
        if (controllerPicker.showPicker) {
          try {
            controllerPicker.showPicker();
          } catch (err) {
            // ignore - user can just open the (now populated) select themselves
          }
        }
      }
    };

    controllerPicker.addEventListener("focus", () => {
      if (!scanned) runScan();
    });
    if (controllerScanBtn) {
      controllerScanBtn.addEventListener("click", runScan);
    }
  }

  // Bed photo drag-and-drop: browsers never expose a dropped file's real
  // filesystem path (the same restriction the field's own hint text
  // explains), so a drop can't "autofill the path" the way pasting one
  // does - instead it uploads the file's actual bytes to the server
  // (see /bed/<id>/photo/upload in app.py) and fills the text field with
  // the resulting /static/... URL, same as if that path had been typed.
  // Only the file touches disk here; it's still not saved to the bed's
  // record until "Запази настройките" is submitted, same as every other
  // field on this form.
  const photoDropZone = document.getElementById("photo-drop-zone");
  if (photoDropZone) {
    const picturePathInput = document.getElementById("picture-path-input");
    const photoFileInput = document.getElementById("photo-file-input");
    const photoBrowseBtn = document.getElementById("photo-browse-btn");
    const photoUploadError = document.getElementById("photo-upload-error");
    const photoUploadErrorText = document.getElementById("photo-upload-error-text");
    const uploadUrl = photoDropZone.dataset.uploadUrl;
    let previewObjectUrl = null;

    function showPhotoError(message) {
      photoUploadErrorText.textContent = message;
      photoUploadError.hidden = false;
    }

    async function uploadPhoto(file) {
      photoUploadError.hidden = true;
      if (!file.type.startsWith("image/")) {
        showPhotoError("Файлът не изглежда да е изображение.");
        return;
      }

      // Instant local preview while the upload is in flight, so staff
      // sees feedback immediately rather than waiting on the round trip.
      if (previewObjectUrl) URL.revokeObjectURL(previewObjectUrl);
      previewObjectUrl = URL.createObjectURL(file);
      // Scoped to the settings panel - the operate section above also has
      // its own .bed-photo (same bed, shown while settings is closed), and
      // a bare document-wide query would hit that hidden one first instead
      // of the thumbnail next to this drop zone.
      const previewImg = document.querySelector("#bed-settings-panel .bed-photo");
      if (previewImg) previewImg.src = previewObjectUrl;

      const formData = new FormData();
      formData.append("photo", file);
      try {
        const res = await fetch(uploadUrl, { method: "POST", body: formData });
        const data = await res.json();
        if (!data.ok) {
          showPhotoError(data.error || "Качването се провали.");
          return;
        }
        // picture_path is the server's real absolute filesystem path now
        // (see app.py's bed_photo_upload - it's served through
        // /bed/<id>/photo, the same as a manually-typed path, not a
        // browser-loadable URL), so only the text field takes it; the
        // local blob preview from above is already showing the right
        // image and needs no update now that the upload's done.
        picturePathInput.value = data.picture_path;
      } catch (err) {
        showPhotoError("Мрежова грешка при качване на файла.");
      }
    }

    photoBrowseBtn.addEventListener("click", () => photoFileInput.click());
    photoFileInput.addEventListener("change", () => {
      if (photoFileInput.files[0]) uploadPhoto(photoFileInput.files[0]);
      photoFileInput.value = "";
    });

    ["dragenter", "dragover"].forEach((evtName) => {
      photoDropZone.addEventListener(evtName, (evt) => {
        evt.preventDefault();
        photoDropZone.classList.add("photo-drop-zone--active");
      });
    });
    ["dragleave", "dragend"].forEach((evtName) => {
      photoDropZone.addEventListener(evtName, () => {
        photoDropZone.classList.remove("photo-drop-zone--active");
      });
    });
    photoDropZone.addEventListener("drop", (evt) => {
      evt.preventDefault();
      photoDropZone.classList.remove("photo-drop-zone--active");
      const file = evt.dataTransfer.files[0];
      if (file) uploadPhoto(file);
    });
  }

  // Error banner dismiss (hw_error / payment_error / generic ?error= on
  // various pages) - class-based so more than one banner can appear on a
  // page without id collisions.
  document.querySelectorAll(".hw-error-banner").forEach((banner) => {
    const dismiss = banner.querySelector(".hw-error-dismiss");
    if (dismiss) dismiss.addEventListener("click", () => banner.remove());
  });

  // Barcode-scanned fields elsewhere (e.g. pasting a card number while
  // issuing or editing a card): the scanner's trailing Enter would
  // otherwise submit that form immediately, possibly before the other
  // fields (deposit, name, ...) have been filled in. The card-search field
  // above has its own smarter Enter handling instead of this generic one.
  document.querySelectorAll(".js-barcode-field").forEach((input) => {
    input.addEventListener("keydown", (evt) => {
      if (evt.key === "Enter") evt.preventDefault();
    });
  });

  // The bottom bar's "Информация" button looks like a plain about-this-app
  // link (see app.py's BOTTOM_BUTTONS/app_info) - a normal click just
  // follows its href there. Double right-clicking it instead opens the
  // real Protocol report. The native context menu is suppressed on every
  // right-click here regardless of count, so it never flashes on screen
  // even for a single right-click.
  const infoBtn = document.querySelector('.bottom-btn[data-id="protocol"]');
  if (infoBtn) {
    let lastRightClickAt = 0;
    infoBtn.addEventListener("contextmenu", (evt) => {
      evt.preventDefault();
      const now = Date.now();
      if (now - lastRightClickAt < 500) {
        lastRightClickAt = 0;
        window.location.href = "/protocol";
      } else {
        lastRightClickAt = now;
      }
    });
  }

  // Session payment: a client card is found by typing part of its number,
  // owner name, or phone (a plain <select> of every active card doesn't
  // scale once a studio has issued hundreds of cards - same reasoning as
  // the search box on the Cards page). With a card selected, the amount
  // slider, its maximum and the cash due all come from a server quote: the
  // card is charged at its recharge options' own per-bed rates, which the
  // bed's flat price here can't predict.
  // Minutes the payment covers: the whole session when starting, but only
  // the minutes above what's already paid when adding to a running one
  // (data-base-min, see _session_form.html).
  function billableMin(input) {
    if (!input) return 0;
    const base = parseFloat(input.dataset.baseMin || "0");
    return Math.max(0, parseFloat(input.value || "0") - base);
  }

  // Forms with data-confirm ask first in a Yes/No dialog (#confirm-dialog)
  // rather than the browser's confirm(), whose OK/Cancel can't be relabeled.
  // "Не" is focused by default, so a stray Enter never deletes anything.
  const confirmDialog = document.getElementById("confirm-dialog");
  let askConfirm = null; // (text, yesLabel, form): submits form on "yes"
  if (confirmDialog) {
    let pendingForm = null;
    askConfirm = (text, yesLabel, form) => {
      pendingForm = form;
      document.getElementById("confirm-dialog-text").textContent = text;
      document.getElementById("confirm-dialog-yes").textContent = yesLabel;
      confirmDialog.showModal();
      document.getElementById("confirm-dialog-no").focus();
    };
    document.querySelectorAll("form[data-confirm]").forEach((form) => {
      form.addEventListener("submit", (evt) => {
        evt.preventDefault();
        askConfirm(form.dataset.confirm, form.dataset.confirmYes || "Да, изтрий", form);
      });
    });
    document.getElementById("confirm-dialog-no").addEventListener("click", () => confirmDialog.close());
    document.getElementById("confirm-dialog-yes").addEventListener("click", () => {
      confirmDialog.close();
      if (pendingForm) pendingForm.submit(); // submit() skips the listener above
    });
    // Esc closes the dialog natively without submitting - same as "Не".
  }

  // Plain notice dialog (see #alert-dialog in base.html) - whoever fills
  // its text and calls showModal() just needs this one close handler.
  const alertDialog = document.getElementById("alert-dialog");
  if (alertDialog) {
    document.getElementById("alert-dialog-ok").addEventListener("click", () => alertDialog.close());
  }

  // The same dialog, waited for: resolves once the operator closes it.
  function notice(text, buttonLabel = "Разбрах") {
    return new Promise((resolve) => {
      if (!alertDialog) {
        window.alert(text);
        resolve();
        return;
      }
      const ok = document.getElementById("alert-dialog-ok");
      document.getElementById("alert-dialog-text").textContent = text;
      ok.textContent = buttonLabel;
      alertDialog.addEventListener("close", () => {
        ok.textContent = "Разбрах";
        resolve();
      }, { once: true });
      alertDialog.showModal();
      ok.focus();
    });
  }

  // After a session was stopped early (?refund=<session id>, see app.py's
  // _back_after_bed_action): say what to hand back in cash, then give the
  // chip card its money - up to its allowed attempts, asking for the card
  // between them, and paying it out in cash once they're used up. The main
  // screen also picks up chip card refunds left waiting, e.g. if the
  // operator went elsewhere before they were done.
  async function showRefunds() {
    const params = new URLSearchParams(window.location.search);
    const sessionId = params.get("refund");
    const onMainScreen = Boolean(document.querySelector(".bed-grid"));
    if (!sessionId && !onMainScreen) return;
    if (sessionId) {
      params.delete("refund"); // not again on reload
      const query = params.toString();
      history.replaceState(null, "", window.location.pathname + (query ? `?${query}` : "") + window.location.hash);
    }
    let summary;
    try {
      const res = await fetch(`/api/refunds${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`);
      if (!res.ok) return;
      summary = await res.json();
    } catch (err) {
      return;
    }
    const euro = (amount) => `${amount.toFixed(2)} €`;
    if (summary.cash > 0) {
      const cards = summary.cards.map((c) => `\n${euro(c.amount)} са върнати по карта ${c.label}.`).join("");
      await notice(`Сесията е спряна преди края си.\n\nВърнете ${euro(summary.cash)} в брой на клиента.${cards}`);
    }
    for (const chip of summary.chips) {
      let result = chip;
      let error = null;
      do {
        if (error !== null) {
          await notice(
            `${error}\n\nПоставете чип карта ${chip.label} в четеца, за да ѝ се върнат ${euro(chip.amount)}.\n` +
              `Опит ${result.attempts} от ${result.max_attempts}.`,
            "Опитай отново"
          );
        }
        try {
          const res = await fetch(`/api/chip-refunds/${chip.id}/attempt`, { method: "POST" });
          result = await res.json();
          error = result.error;
        } catch (err) {
          error = "Мрежова грешка.";
        }
      } while (result.status === "pending");
      if (result.status === "done") {
        await notice(`${euro(chip.amount)} са върнати на чип карта ${chip.label}.`);
      } else if (result.status === "cash") {
        await notice(
          `Сумата не можа да бъде върната на чип карта ${chip.label}.\n\nВърнете ${euro(chip.amount)} в брой на клиента.`
        );
      }
    }
  }
  showRefunds();

  // A <input list=...> holding a value (e.g. bed_detail's lamp-hours field,
  // pre-filled on load or already set from a previous pick) would otherwise
  // have the browser's own datalist autocomplete filter the preset dropdown
  // down to just that one matching value. Clearing it first shows the full
  // list again; mousedown (not just focus) is needed too, since picking a
  // value from the list never blurs the field, so a second click to reopen
  // the dropdown is "already focused" and wouldn't otherwise re-clear it.
  // Either way the original value is restored on blur if nothing was picked
  // or typed.
  document.querySelectorAll("input[list]").forEach((input) => {
    const clearForList = () => {
      if (input.value !== "") {
        input.dataset.prefill = input.value;
        input.value = "";
      }
    };
    input.addEventListener("focus", clearForList);
    input.addEventListener("mousedown", clearForList);
    input.addEventListener("blur", () => {
      if (input.value === "" && input.dataset.prefill) {
        input.value = input.dataset.prefill;
      }
    });
  });

  // A card that can't cover the whole session: the operator has to agree to
  // collect the rest in cash before the form is submitted.
  function askLowBalance(cardAmount, cashAmount, form) {
    const adding = parseFloat(document.getElementById("session-length").dataset.baseMin || "0") > 0;
    askConfirm(
      "Балансът по картата не стига!\n\n" +
        `От картата: ${cardAmount.toFixed(2)} €\n` +
        `Вземете в брой: ${cashAmount.toFixed(2)} €\n\n` +
        (adding ? "Да се добавят ли минутите?" : "Да започне ли сесията?"),
      adding ? "Да, добави" : "Да, старт",
      form
    );
  }

  const extendToggle = document.getElementById("extend-toggle");
  const extendPanel = document.getElementById("extend-panel");
  const extendCancel = document.getElementById("extend-cancel");
  if (extendToggle && extendPanel) {
    // While adding minutes, the start/stop controls (and everything else
    // in the status panel that isn't the live progress) just repeat info
    // the extend panel already shows (current time, price...) or doesn't
    // apply (stopping) - collapsing it to the progress indicator alone
    // removes the clutter. The toggle itself is part of that clutter once
    // open (it would just read "+ Добави минути" while already doing
    // exactly that), so it hides too - closing instead happens from the
    // extend panel's own header button.
    const statusPanel = extendToggle.closest(".status-panel");
    function setExtendOpen(open) {
      extendPanel.hidden = !open;
      extendToggle.setAttribute("aria-expanded", String(open));
      if (statusPanel) statusPanel.classList.toggle("status-panel--extending", open);
      if (open) {
        sessionDial?.focus({ preventScroll: true });
        extendPanel.scrollIntoView({ block: "end" }); // all of it, down to the button
      }
    }
    extendToggle.addEventListener("click", () => setExtendOpen(extendPanel.hidden));
    extendCancel?.addEventListener("click", () => setExtendOpen(false));
    // "Добави минути" in the main screen's right-click menu
    if (window.location.hash === "#extend") setExtendOpen(true);
  }
  const extraMinEl = document.getElementById("session-extra-min");
  const extendLengthInput = document.getElementById("session-length");
  if (extraMinEl && extendLengthInput) {
    extendLengthInput.addEventListener("input", () => {
      extraMinEl.textContent = String(billableMin(extendLengthInput));
    });
  }

  const paymentCardIdInput = document.getElementById("payment-card-id");
  const paymentCardSearchInput = document.getElementById("payment-card-search");
  const paymentCardResults = document.getElementById("payment-card-results");
  const paymentCardAmountField = document.getElementById("payment-card-amount-field");
  const paymentCardAmountInput = document.getElementById("payment-card-amount");
  const paymentCashDue = document.getElementById("payment-cash-due");
  const paymentCardBalanceInfo = document.getElementById("payment-card-balance-info");
  const paymentCardBalanceAmount = document.getElementById("payment-card-balance-amount");
  const paymentCardBalanceMinutes = document.getElementById("payment-card-balance-minutes");
  const sessionLengthInput = document.getElementById("session-length");

  if (
    paymentCardIdInput && paymentCardSearchInput && paymentCardResults &&
    paymentCardAmountField && paymentCardAmountInput && paymentCashDue
  ) {
    const pricePerMin = parseFloat(paymentCardSearchInput.dataset.pricePerMin || "0");
    const bedId = paymentCardSearchInput.dataset.bedId;
    let selectedBalance = 0;
    // Card balance is used first: a freshly selected card starts at the
    // most it can cover, and keeps tracking that maximum as the session
    // length changes - until staff deliberately move the slider below it.
    let cardAtMax = true;
    let searchTimer = null;
    let quoteTimer = null;
    let quoteSeq = 0; // drops replies overtaken by a newer change
    let applyingQuote = false;
    const paymentCardAmountValue = document.getElementById("card-amount-value");
    const paymentCashDueRow = document.getElementById("payment-cash-due-row");
    const scanError = document.getElementById("payment-scan-error");
    const paymentForm = paymentCardSearchInput.form;

    const totalMin = () => billableMin(sessionLengthInput);

    function updateCashDueLocally() {
      const chipField = document.getElementById("payment-chip-amount-field");
      const chipPays = chipField && !chipField.hidden;
      if (paymentCardIdInput.value || chipPays) return; // only the server knows the card's rates
      paymentCashDue.textContent = `${(totalMin() * pricePerMin).toFixed(2)} €`;
    }

    // At the maximum, ask for the whole balance and let the server cap it at
    // what the session costs at the card's own rates.
    function requestedCardAmount() {
      if (!paymentCardIdInput.value) return "0";
      return cardAtMax ? String(selectedBalance) : paymentCardAmountInput.value || "0";
    }

    function showCardAmount(amount, max) {
      applyingQuote = true;
      paymentCardAmountInput.max = max.toFixed(2);
      paymentCardAmountInput.value = amount.toFixed(2);
      paymentCardAmountInput.dispatchEvent(new Event("input")); // label + fill
      applyingQuote = false;
    }

    function renderCardBalanceInfo(data) {
      if (!paymentCardIdInput.value || data.card_balance_after === undefined) {
        paymentCardBalanceInfo.hidden = true;
        return;
      }
      paymentCardBalanceAmount.textContent = `${data.card_balance_after.toFixed(2)} €`;
      paymentCardBalanceMinutes.textContent = `(≈ ${data.card_minutes_after.toFixed(1)} мин на този солариум)`;
      paymentCardBalanceInfo.hidden = false;
    }

    function quoteUrl() {
      const params = new URLSearchParams({
        bed_id: bedId,
        total_min: totalMin(),
        card_id: paymentCardIdInput.value,
        card_amount: requestedCardAmount(),
      });
      return `/api/sessions/quote?${params.toString()}`;
    }

    function fetchQuote() {
      if (!bedId) return;
      const cardId = paymentCardIdInput.value;
      const url = quoteUrl();
      const seq = ++quoteSeq;
      clearTimeout(quoteTimer);
      if (!cardId) return; // plain cash, see updateCashDueLocally (or a chip card, below)
      quoteTimer = setTimeout(async () => {
        try {
          const res = await fetch(url);
          if (!res.ok) return;
          const data = await res.json();
          if (seq !== quoteSeq || paymentCardIdInput.value !== cardId) return;
          showCardAmount(data.card_amount, data.card_amount_max);
          paymentCashDue.textContent = `${data.cash_amount.toFixed(2)} €`;
          renderCardBalanceInfo(data);
        } catch (err) {
          // leave the last shown amounts in place on a transient network hiccup
        }
      }, 150);
    }

    function setCardAmount(toMax) {
      if (!paymentCardIdInput.value) return;
      cardAtMax = toMax;
      paymentCardAmountInput.value = toMax ? paymentCardAmountInput.max : 0;
      paymentCardAmountInput.dispatchEvent(new Event("input"));
    }

    function clearSelection() {
      paymentCardIdInput.value = "";
      selectedBalance = 0;
      paymentCardAmountField.hidden = true;
      showCardAmount(0, 0);
      paymentCardBalanceInfo.hidden = true;
      updateCashDueLocally();
      fetchQuote();
    }

    function selectCard(card) {
      showScanError("");
      paymentCardIdInput.value = card.id;
      paymentCardIdInput.dispatchEvent(new Event("change")); // drops a chip card, see below
      selectedBalance = card.balance;
      paymentCardSearchInput.value = card.label;
      paymentCardResults.hidden = true;
      paymentCardAmountField.hidden = false;
      cardAtMax = true;
      fetchQuote();
    }

    function selectCardOption(opt) {
      if (!opt || opt.disabled || !opt.value) return;
      selectCard({ id: opt.value, balance: parseFloat(opt.dataset.balance || "0"), label: opt.dataset.label });
    }

    function showScanError(text) {
      if (!scanError) return;
      scanError.hidden = !text;
      document.getElementById("payment-scan-error-text").textContent = text;
      if (text) scanError.scrollIntoView({ block: "center" });
    }

    // The active card with exactly this number, or null. Throws when the
    // server can't be reached.
    async function findCardByNumber(number) {
      const res = await fetch(`/api/cards/search?number=${encodeURIComponent(number)}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return (await res.json()).cards[0] || null;
    }

    // The list only shows while there's something typed: an empty field has
    // nothing to look for (and listing every card on focus flickered, see
    // the click-outside handler below). An answer for text that has changed
    // since is dropped, so clearing the field can't bring the list back.
    async function runCardSearch(q) {
      if (!q) {
        paymentCardResults.hidden = true;
        return;
      }
      try {
        const res = await fetch(`/api/cards/search?q=${encodeURIComponent(q)}`);
        if (!res.ok) return;
        const data = await res.json();
        if (paymentCardSearchInput.value.trim() !== q || paymentCardIdInput.value) return;
        paymentCardResults.innerHTML = "";
        if (!data.cards || data.cards.length === 0) {
          const opt = document.createElement("option");
          opt.textContent = "Няма намерени карти";
          opt.disabled = true;
          paymentCardResults.appendChild(opt);
        } else {
          data.cards.forEach((card) => {
            const opt = document.createElement("option");
            opt.value = card.id;
            opt.dataset.balance = card.balance;
            opt.dataset.label = card.label;
            opt.textContent = `${card.label} — баланс ${card.balance.toFixed(2)} €`;
            paymentCardResults.appendChild(opt);
          });
        }
        paymentCardResults.hidden = false;
      } catch (err) {
        // transient network hiccup - leave whatever results were already shown
      }
    }

    paymentCardSearchInput.addEventListener("input", () => {
      showScanError("");
      if (paymentCardIdInput.value) clearSelection();
      const q = paymentCardSearchInput.value.trim();
      clearTimeout(searchTimer);
      if (!q) paymentCardResults.hidden = true;
      else searchTimer = setTimeout(() => runCardSearch(q), 200);
    });

    paymentCardSearchInput.addEventListener("focus", () => {
      if (!paymentCardIdInput.value) runCardSearch(paymentCardSearchInput.value.trim());
    });

    // A barcode reader "types" the card number into whatever field has
    // focus and finishes with an Enter keystroke - inside this <form>,
    // that's enough to submit it immediately (starting the session with
    // whatever was selected, or with nothing) before staff can react.
    // Swallow that Enter, and since a scanned number almost always narrows
    // the search to exactly one card, use it to select that card right
    // away instead - the staff still presses Start themselves.
    paymentCardSearchInput.addEventListener("keydown", async (evt) => {
      if (evt.key !== "Enter") return;
      evt.preventDefault();
      if (paymentCardIdInput.value) return; // already picked (some scanners send Enter twice)
      clearTimeout(searchTimer);
      const q = paymentCardSearchInput.value.trim();
      const exact = q ? await findCardByNumber(q).catch(() => null) : null;
      if (exact) {
        selectCard(exact);
        return;
      }
      await runCardSearch(q);
      if (paymentCardResults.options.length === 1) selectCardOption(paymentCardResults.options[0]);
    });

    // Scanning a card while the focus is anywhere but a text field (the
    // session-length dial has it when the page opens) selects it to pay
    // with. It doesn't start the session: the scanner's own Enter is
    // swallowed (captureCardScans), and the operator starts it deliberately.
    async function payWithScannedCard(number) {
      if (paymentCardSearchInput.dataset.enabled === "0") {
        showScanError("Студиото работи само с чип карти. Нищо не е стартирано.");
        return;
      }
      try {
        // Same as typing in the search field: drops a selected card or chip.
        paymentCardSearchInput.value = "";
        paymentCardSearchInput.dispatchEvent(new Event("input"));
        clearTimeout(searchTimer);
        const card = await findCardByNumber(number);
        if (!card) {
          showScanError(`Няма активна карта с номер ${number}. Нищо не е стартирано.`);
          return;
        }
        selectCard(card);
      } catch (err) {
        showScanError("Картата не може да бъде проверена. Нищо не е стартирано - опитайте отново.");
      }
    }
    // Not while "add minutes" is closed.
    if (paymentForm) captureCardScans(payWithScannedCard, () => paymentForm.offsetParent !== null);

    // When the card's whole balance isn't enough, the operator has to agree
    // to collect the rest in cash first. Lowering the card amount by hand is
    // already a deliberate choice, so that isn't asked about again.
    let checkingBalance = false;
    if (paymentForm) {
      paymentForm.addEventListener("submit", async (evt) => {
        if (checkingBalance) {
          evt.preventDefault();
          return;
        }
        if (!paymentCardIdInput.value || !cardAtMax) return;
        evt.preventDefault();
        checkingBalance = true;
        try {
          const res = await fetch(quoteUrl());
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const data = await res.json();
          if (data.cash_amount > 0) {
            askLowBalance(data.card_amount, data.cash_amount, paymentForm);
          } else {
            paymentForm.submit(); // skips this listener
          }
        } catch (err) {
          showScanError("Балансът по картата не може да бъде проверен. Нищо не е стартирано - опитайте отново.");
        } finally {
          checkingBalance = false;
        }
      });
    }

    paymentCardResults.addEventListener("change", () => {
      selectCardOption(paymentCardResults.selectedOptions[0]);
    });

    paymentCardAmountInput.addEventListener("input", (evt) => {
      if (applyingQuote) return;
      // Only a real drag/keypress changes the preference - programmatic
      // updates (synthetic events) already set cardAtMax themselves.
      if (evt.isTrusted) {
        cardAtMax = parseFloat(paymentCardAmountInput.value) >= parseFloat(paymentCardAmountInput.max);
      }
      fetchQuote();
    });

    // Submit exactly what was quoted, even if the last quote is still on its way.
    if (paymentForm) {
      paymentForm.addEventListener("formdata", (evt) => {
        evt.formData.set("card_amount", requestedCardAmount());
      });
    }

    if (paymentCardAmountValue) {
      paymentCardAmountValue.addEventListener("dblclick", () => setCardAmount(true));
    }
    if (paymentCashDueRow) {
      paymentCashDueRow.addEventListener("dblclick", () => setCardAmount(false));
    }

    document.addEventListener("click", (evt) => {
      if (evt.target !== paymentCardSearchInput && !paymentCardResults.contains(evt.target)) {
        paymentCardResults.hidden = true;
      }
    });

    if (sessionLengthInput) {
      sessionLengthInput.addEventListener("input", () => {
        updateCashDueLocally();
        fetchQuote();
      });
    }

    updateCashDueLocally();
  }

  // Chip card payment on the session-start form - the physical card IS
  // the balance, so there's no search: the reader is polled and a card is
  // read and used as soon as it's inserted, and dropped when it's removed.
  // Mutually exclusive with the virtual card above - picking one clears
  // the other, since starting a session only ever applies one payment
  // source (see models.start_session_with_payment).
  const paymentChipSection = document.getElementById("payment-chip-section");
  const paymentChipAmountField = document.getElementById("payment-chip-amount-field");
  const paymentChipAmountInput = document.getElementById("payment-chip-amount");
  const paymentChipInfo = document.getElementById("payment-chip-info");

  if (paymentChipSection && paymentChipAmountField && paymentChipAmountInput && paymentChipInfo) {
    const CHIP_HINT = "Поставете чип картата в четеца.";
    const chipBedId = paymentChipSection.dataset.bedId;
    const chipPricePerMin = parseFloat(paymentChipSection.dataset.pricePerMin || "0");
    const chipForm = paymentChipAmountInput.form;
    let chipBalance = 0;
    let chipClientNumber = null;
    let chipStudioNumber = null;
    let chipLabel = "";
    let chipQuoteTimer = null;
    let chipQuoteSeq = 0; // drops replies overtaken by a newer change
    let applyingChipQuote = false;
    let chipAtMax = true; // same card-first rule as the virtual card above
    const paymentChipAmountValue = document.getElementById("chip-amount-value");
    const paymentChipCashDueRow = document.getElementById("payment-cash-due-row");

    const chipTotalMin = () => billableMin(sessionLengthInput);

    function clearVirtualCardForChip() {
      if (paymentCardIdInput && paymentCardIdInput.value) {
        paymentCardIdInput.value = "";
        if (paymentCardSearchInput) paymentCardSearchInput.value = "";
        if (paymentCardAmountField) paymentCardAmountField.hidden = true;
        if (paymentCardAmountInput) paymentCardAmountInput.value = 0;
        if (paymentCardBalanceInfo) paymentCardBalanceInfo.hidden = true;
      }
    }

    function showChipAmount(amount, max) {
      applyingChipQuote = true;
      paymentChipAmountInput.max = max.toFixed(2);
      paymentChipAmountInput.value = amount.toFixed(2);
      paymentChipAmountInput.dispatchEvent(new Event("input")); // label + fill
      applyingChipQuote = false;
    }

    function clearChipSelection() {
      clearTimeout(chipQuoteTimer);
      chipQuoteSeq += 1;
      chipClientNumber = null;
      chipBalance = 0;
      paymentChipAmountField.hidden = true;
      showChipAmount(0, 0);
      const barcodePays = paymentCardIdInput && paymentCardIdInput.value;
      if (paymentCashDue && !barcodePays) {
        paymentCashDue.textContent = `${(chipTotalMin() * chipPricePerMin).toFixed(2)} €`;
      }
    }

    function setChipAmount(toMax) {
      if (chipClientNumber === null) return;
      chipAtMax = toMax;
      paymentChipAmountInput.value = toMax ? paymentChipAmountInput.max : 0;
      paymentChipAmountInput.dispatchEvent(new Event("input"));
    }

    // Like a barcode card's: at the maximum, offer the whole balance and let
    // the server cap it at what the session costs at the card's own prices.
    function requestedChipAmount() {
      if (chipClientNumber === null) return "0";
      return chipAtMax ? String(chipBalance) : paymentChipAmountInput.value || "0";
    }

    function chipQuoteUrl() {
      const params = new URLSearchParams({
        bed_id: chipBedId,
        total_min: chipTotalMin(),
        chip_amount: requestedChipAmount(),
        client_number: chipClientNumber,
        studio_number: chipStudioNumber,
        balance: chipBalance,
      });
      return `/api/chipcard/quote?${params.toString()}`;
    }

    function fetchChipQuote() {
      if (!chipBedId || chipClientNumber === null) return;
      const url = chipQuoteUrl();
      const seq = ++chipQuoteSeq;
      clearTimeout(chipQuoteTimer);
      chipQuoteTimer = setTimeout(async () => {
        try {
          const res = await fetch(url);
          if (!res.ok) return;
          const data = await res.json();
          if (seq !== chipQuoteSeq) return;
          showChipAmount(data.card_amount, data.card_amount_max);
          if (paymentCashDue) paymentCashDue.textContent = `${data.cash_amount.toFixed(2)} €`;
          paymentChipInfo.textContent =
            `${chipLabel} — остатък ${data.card_balance_after.toFixed(2)} € ` +
            `(≈ ${data.card_minutes_after.toFixed(1)} мин на този солариум)`;
        } catch (err) {
          // leave the last shown amounts in place on a transient network hiccup
        }
      }, 150);
    }

    function useChipCard(data) {
      const card = data.card;
      if (card.client_number === null || card.balance === null) {
        clearChipSelection();
        paymentChipInfo.textContent = card.client_number === null
          ? "Картата не е издадена. Издайте я от страница Карти."
          : "Балансът на картата не може да бъде прочетен.";
        return;
      }
      clearVirtualCardForChip();
      chipClientNumber = card.client_number;
      chipStudioNumber = card.studio_number;
      chipBalance = card.balance;
      const name = (data.known && data.known.name) || card.client_name || "";
      chipLabel = `Чип карта №${card.client_number}${name ? " — " + name : ""}`;
      paymentChipInfo.textContent = `${chipLabel} — баланс ${card.balance.toFixed(2)} €`;
      paymentChipAmountField.hidden = false;
      chipAtMax = true;
      fetchChipQuote();
    }

    const CHIP_POLL_MS = 1000;
    const CHIP_POLL_NO_READER_MS = 5000;
    const CHIP_READ_TRIES = 3; // a card still sliding in can fail the first read
    let chipToken = null; // the reader state already dealt with (null: none yet)
    let chipReadFailures = 0;

    // One look at the reader. Returns the delay until the next one.
    async function pollChipReader() {
      // Leave things alone while the form isn't in use, or while the operator
      // is confirming amounts that must not change under the dialog.
      if (document.hidden || chipForm.offsetParent === null || (confirmDialog && confirmDialog.open)) {
        return CHIP_POLL_MS;
      }
      const barcodeCardId = () => (paymentCardIdInput ? paymentCardIdInput.value : "");
      const res = await fetch("/api/chipcard/status");
      if (!res.ok) return CHIP_POLL_NO_READER_MS;
      const status = await res.json();
      const hasReader = status.state !== "no_reader";
      paymentChipSection.hidden = !hasReader;
      if (status.state !== "present") {
        if (chipClientNumber !== null) clearChipSelection();
        paymentChipInfo.textContent = CHIP_HINT;
        chipToken = status.token;
        chipReadFailures = 0;
        return hasReader ? CHIP_POLL_MS : CHIP_POLL_NO_READER_MS;
      }
      if (status.token === chipToken) return CHIP_POLL_MS;

      const cardIdBefore = barcodeCardId();
      if (chipToken === null && cardIdBefore) {
        // It was already in the reader when the operator chose a barcode card.
        chipToken = status.token;
        return CHIP_POLL_MS;
      }
      if (chipClientNumber !== null) clearChipSelection(); // swapped for another card
      const data = await (await fetch("/api/chipcard/read")).json();
      if (barcodeCardId() && barcodeCardId() !== cardIdBefore) {
        chipToken = status.token; // a barcode card was scanned meanwhile - it wins
        return CHIP_POLL_MS;
      }
      if (!data.ok) {
        chipReadFailures += 1;
        if (chipReadFailures >= CHIP_READ_TRIES) {
          chipToken = status.token;
          chipReadFailures = 0;
          paymentChipInfo.textContent = `${data.error || "Грешка при четене."} Извадете картата и я поставете отново.`;
        }
        return CHIP_POLL_MS;
      }
      chipToken = status.token;
      chipReadFailures = 0;
      useChipCard(data);
      return CHIP_POLL_MS;
    }

    (async function chipPollLoop() {
      let delay = CHIP_POLL_NO_READER_MS;
      try {
        delay = await pollChipReader();
      } catch (err) {
        // transient network hiccup - try again later
      }
      setTimeout(chipPollLoop, delay);
    })();

    // Same rule as for barcode cards: if the whole balance isn't enough, the
    // operator has to agree to collect the rest in cash first.
    let checkingChip = false;
    chipForm.addEventListener("submit", async (evt) => {
      if (chipClientNumber === null || !chipAtMax || !askConfirm) return;
      evt.preventDefault();
      if (checkingChip) return;
      checkingChip = true;
      try {
        const res = await fetch(chipQuoteUrl());
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (data.cash_amount > 0) askLowBalance(data.card_amount, data.cash_amount, chipForm);
        else chipForm.submit(); // skips this listener
      } catch (err) {
        paymentChipInfo.textContent = "Плащането не може да бъде проверено. Нищо не е стартирано - опитайте отново.";
      } finally {
        checkingChip = false;
      }
    });

    // Submit exactly what was quoted, even if the last quote is still on its way.
    chipForm.addEventListener("formdata", (evt) => {
      evt.formData.set("chip_amount", requestedChipAmount());
    });

    paymentChipAmountInput.addEventListener("input", (evt) => {
      if (applyingChipQuote) return;
      if (evt.isTrusted) {
        chipAtMax = parseFloat(paymentChipAmountInput.value) >= parseFloat(paymentChipAmountInput.max);
      }
      fetchChipQuote();
    });

    if (paymentChipAmountValue) {
      paymentChipAmountValue.addEventListener("dblclick", () => setChipAmount(true));
    }
    if (paymentChipCashDueRow) {
      paymentChipCashDueRow.addEventListener("dblclick", () => setChipAmount(false));
    }

    if (sessionLengthInput) {
      sessionLengthInput.addEventListener("input", () => {
        if (chipClientNumber !== null) fetchChipQuote();
      });
    }

    // Typing in the virtual-card search (above) or picking a card there means
    // staff want that instead - drop any chip selection so only one payment
    // source applies.
    function dropChipForBarcode() {
      if (chipClientNumber === null) return;
      clearChipSelection();
      paymentChipInfo.textContent = "Плащате с баркод карта. За плащане с чип картата я поставете отново.";
    }
    if (paymentCardSearchInput) paymentCardSearchInput.addEventListener("input", dropChipForBarcode);
    if (paymentCardIdInput) paymentCardIdInput.addEventListener("change", dropChipForBarcode);
  }

  // Collapsible "add product"/"add service" panel on the Cosmetics and
  // Services pages - same show/hide idiom as the bed-settings panel above.
  function initCollapsibleFormToggle(toggleId, panelId) {
    const toggle = document.getElementById(toggleId);
    const panel = document.getElementById(panelId);
    if (!toggle || !panel) return;
    toggle.addEventListener("click", () => {
      const willOpen = panel.hidden;
      panel.hidden = !willOpen;
      toggle.setAttribute("aria-expanded", String(willOpen));
      toggle.classList.toggle("settings-toggle--open", willOpen);
    });
  }
  initCollapsibleFormToggle("product-form-toggle", "product-form-panel");
  initCollapsibleFormToggle("service-form-toggle", "service-form-panel");

  // Basket checkout: pick items from a searchable list (double-click adds
  // one unit), double-click a basket line to remove one, then pay with an
  // optional card (searched the same way as the session-start page) plus
  // cash for the rest - built for a catalog of 100+ items, where a
  // one-card-per-item grid with an inline sell form per item stopped
  // being usable. Shared by Cosmetics (products, stock-limited - items
  // carry a data-stock cap) and Services (no stock concept at all - a
  // row with no data-stock attribute parses as NaN, and qty >= NaN is
  // always false, so the same cap check is naturally a no-op for them).
  // The two pages never share a tab, so it's safe for them to also share
  // the basket/checkout element ids below (basket-list, checkout-*) -
  // only the item-list ids and the hidden field name submitted differ,
  // which is what cfg parameterizes.
  function initPosBasket(cfg) {
  const productSearchInput = document.getElementById(cfg.searchId);
  const productListEl = document.getElementById(cfg.listId);
  const basketListEl = document.getElementById("basket-list");
  const basketEmptyEl = document.getElementById("basket-empty");
  const basketTotalEl = document.getElementById("basket-total");
  const checkoutSubmitBtn = document.getElementById("checkout-submit-btn");
  const checkoutForm = document.getElementById("checkout-form");
  const checkoutCardIdInput = document.getElementById("checkout-card-id");
  const checkoutCardSearchInput = document.getElementById("checkout-card-search");
  const checkoutCardResults = document.getElementById("checkout-card-results");
  const checkoutCardAmountField = document.getElementById("checkout-card-amount-field");
  const checkoutCardAmountInput = document.getElementById("checkout-card-amount");
  const checkoutCardAmountValue = document.getElementById("checkout-card-amount-value");
  const checkoutCardBalanceInfo = document.getElementById("checkout-card-balance-info");
  const checkoutCardBalanceAmount = document.getElementById("checkout-card-balance-amount");
  const checkoutCashDue = document.getElementById("checkout-cash-due");

  if (productListEl && basketListEl) {
    const basket = new Map(); // product_id (string) -> {id, name, price, qty}
    let cardBalance = 0;
    let cardSearchTimer = null;
    // Same default as the session-start page: a freshly selected card
    // covers as much of the total as it can, and keeps tracking that
    // maximum as the basket changes - until staff deliberately move the
    // slider (or double-click the cash side) to say otherwise.
    let cardAtMax = true;
    // The real € amount to charge the card, kept separate from
    // checkoutCardAmountInput.value - which gets faked (see
    // renderCardAmountVisual) while the basket is empty, so that fakery
    // can never leak into cash-due, balance-after, or the submitted form.
    let currentCardAmount = 0;

    function basketTotal() {
      let total = 0;
      basket.forEach((line) => { total += line.price * line.qty; });
      return total;
    }

    function cardMax() {
      return Math.max(0, Math.min(cardBalance, basketTotal()));
    }

    // An empty basket makes the slider's own range 0-0 - the generic
    // .range-input wiring then always computes a flat 0% fill (there's no
    // way for it to tell "all of nothing" apart from "none of nothing"
    // from the input's own min/max/value alone), which reads as if the
    // card covered nothing at all. Force it to look full whenever the
    // card is actually set to cover everything, even when that happens
    // to be zero.
    function syncCardAmountFill() {
      if (cardAtMax) checkoutCardAmountInput.style.setProperty("--fill", "100%");
    }

    // A 0-0 range is also mathematically degenerate for the native
    // thumb's own position, not just the fill color: the browser computes
    // that from (value-min)/(max-min), and renders it at the left end
    // when min===max - no CSS override can move it. While the basket is
    // empty, fake a non-zero range so the thumb visually sits at the
    // right end too; disable the input so this can't be dragged into a
    // bogus nonzero amount, and correct the label text back to "0 €"
    // since the generic .range-input wiring would otherwise show "1 €".
    function renderCardAmountVisual() {
      if (basketTotal() === 0) {
        checkoutCardAmountInput.max = "1";
        checkoutCardAmountInput.value = cardAtMax ? "1" : "0";
        checkoutCardAmountInput.disabled = true;
        checkoutCardAmountInput.dispatchEvent(new Event("input"));
        checkoutCardAmountValue.textContent = "0 €";
      } else {
        checkoutCardAmountInput.disabled = false;
        checkoutCardAmountInput.max = cardMax().toFixed(2);
        checkoutCardAmountInput.value = currentCardAmount;
        checkoutCardAmountInput.dispatchEvent(new Event("input"));
      }
      syncCardAmountFill();
    }

    function updateCardAmountBounds() {
      const max = cardMax();
      if (cardAtMax || currentCardAmount > max) currentCardAmount = max;
      renderCardAmountVisual();
    }

    function setCardAmount(toMax) {
      if (!checkoutCardIdInput.value) return;
      cardAtMax = toMax;
      currentCardAmount = toMax ? cardMax() : 0;
      renderCardAmountVisual();
    }

    function updateCashDue() {
      const cardAmount = checkoutCardIdInput.value ? currentCardAmount : 0;
      const cash = Math.max(0, basketTotal() - cardAmount);
      checkoutCashDue.textContent = `${cash.toFixed(2)} €`;
    }

    function updateCardBalanceInfo() {
      if (!checkoutCardIdInput.value) {
        checkoutCardBalanceInfo.hidden = true;
        return;
      }
      // A product sale deducts 1:1 from the card (no per-bed rate to
      // convert through), so unlike the session-start page this needs no
      // server round trip - plain local subtraction is exact.
      checkoutCardBalanceAmount.textContent = `${(cardBalance - currentCardAmount).toFixed(2)} €`;
      checkoutCardBalanceInfo.hidden = false;
    }

    function renderBasket() {
      basketListEl.querySelectorAll(".basket-row").forEach((el) => el.remove());
      let count = 0;
      basket.forEach((line) => {
        count += line.qty;
        const row = document.createElement("div");
        row.className = "basket-row";
        row.title = "Двоен клик за премахване на 1 бр.";
        const nameEl = document.createElement("span");
        nameEl.className = "basket-row__name";
        nameEl.textContent = line.name;
        const qtyEl = document.createElement("span");
        qtyEl.className = "basket-row__qty";
        qtyEl.textContent = `x${line.qty}`;
        const totalEl = document.createElement("span");
        totalEl.className = "basket-row__total";
        totalEl.textContent = `${(line.price * line.qty).toFixed(2)} €`;
        row.append(nameEl, qtyEl, totalEl);
        row.addEventListener("dblclick", () => removeFromBasket(line.id));
        basketListEl.appendChild(row);
      });
      basketEmptyEl.hidden = count > 0;
      basketTotalEl.textContent = `${basketTotal().toFixed(2)} €`;
      checkoutSubmitBtn.disabled = count === 0;
      updateCardAmountBounds();
      updateCashDue();
      updateCardBalanceInfo();
    }

    function addToBasket(row) {
      const id = row.dataset.productId;
      const stock = parseInt(row.dataset.stock, 10);
      const existing = basket.get(id);
      const qty = existing ? existing.qty : 0;
      if (qty >= stock) return; // can't add past the stock on hand
      basket.set(id, { id, name: row.dataset.name, price: parseFloat(row.dataset.price), qty: qty + 1 });
      renderBasket();
    }

    function removeFromBasket(id) {
      const existing = basket.get(id);
      if (!existing) return;
      if (existing.qty <= 1) {
        basket.delete(id);
      } else {
        existing.qty -= 1;
      }
      renderBasket();
    }

    productListEl.querySelectorAll(".product-row").forEach((row) => {
      row.addEventListener("dblclick", (evt) => {
        if (evt.target.closest(".product-restock-form") || evt.target.closest(".product-adjust-toggle")) return;
        addToBasket(row);
      });
    });

    // Stock correction (e.g. after a physical inventory count finds less
    // on the shelf than the system expects) - a small per-row toggle
    // reveals a form to set the counted quantity directly, with an
    // optional reason, rather than making staff compute +/- deltas.
    productListEl.querySelectorAll(".product-adjust-toggle").forEach((btn) => {
      btn.addEventListener("click", () => {
        const panel = btn.closest(".product-item").querySelector(".product-adjust-form");
        if (panel) panel.hidden = !panel.hidden;
      });
    });

    // A scanned barcode doesn't announce whether it's a product or a
    // client's card - so whichever field happens to have the focus (or
    // neither) tries its own kind first and falls back to the other,
    // rather than silently doing nothing when staff scan into the "wrong"
    // field.
    function addProductByExactBarcode(code) {
      const rows = [...productListEl.querySelectorAll(".product-row")];
      const match = rows.find((row) => (row.dataset.barcode || "").toLowerCase() === code.toLowerCase());
      if (match) addToBasket(match);
      return !!match;
    }

    async function selectCardByExactNumber(code) {
      if (!checkoutCardSearchInput) return false;
      try {
        const res = await fetch(`/api/cards/search?number=${encodeURIComponent(code)}`);
        if (!res.ok) return false;
        const card = (await res.json()).cards[0];
        if (!card) return false;
        selectCheckoutCard({ value: card.id, dataset: { balance: card.balance, label: card.label } });
        return true;
      } catch (err) {
        return false; // transient network hiccup - treat as no match
      }
    }

    if (productSearchInput) {
      productSearchInput.addEventListener("input", () => {
        const q = productSearchInput.value.trim().toLowerCase();
        productListEl.querySelectorAll(".product-row").forEach((row) => {
          const item = row.closest(".product-item");
          const barcode = (row.dataset.barcode || "").toLowerCase();
          item.hidden = q.length > 0 && !row.dataset.name.toLowerCase().includes(q)
            && !(barcode && barcode.includes(q));
        });
      });

      // A USB barcode scanner just types the digits then an Enter, like
      // any keyboard - so this is the same "exact barcode match, or the
      // search narrowed down to one visible row" shortcut as the card
      // search fields elsewhere: add it straight to the basket and clear
      // the field, ready for the next scan, instead of leaving staff to
      // double-click it manually. If it's not a product at all, it might
      // be a client's card scanned while this field happened to have
      // focus - try that next, same as the opposite field does below.
      productSearchInput.addEventListener("keydown", async (evt) => {
        if (evt.key !== "Enter") return;
        evt.preventDefault();
        const raw = productSearchInput.value.trim();
        const q = raw.toLowerCase();
        if (!q) return;
        const rows = [...productListEl.querySelectorAll(".product-row")];
        const exact = rows.find((row) => (row.dataset.barcode || "").toLowerCase() === q);
        const visible = rows.filter((row) => !row.closest(".product-item").hidden);
        const match = exact || (visible.length === 1 ? visible[0] : null);
        if (match) {
          addToBasket(match);
        } else if (!(await selectCardByExactNumber(raw))) {
          return;
        }
        productSearchInput.value = "";
        productSearchInput.dispatchEvent(new Event("input"));
      });
    }

    // Restocking or editing a row reloads the page - come back to the same
    // place in the list, with the same search, instead of to the top.
    // "formdata" fires only when a form is really being sent, so cancelling
    // the remove confirmation leaves nothing behind.
    const placeKey = `list-place:${cfg.listId}`;
    const contentEl = document.querySelector(".content");
    productListEl.addEventListener("formdata", () => {
      sessionStorage.setItem(placeKey, JSON.stringify({
        search: productSearchInput ? productSearchInput.value : "",
        list: productListEl.scrollTop,
        page: contentEl.scrollTop,
      }));
    });
    const savedPlace = JSON.parse(sessionStorage.getItem(placeKey) || "null");
    sessionStorage.removeItem(placeKey);
    if (savedPlace) {
      if (productSearchInput && savedPlace.search) {
        productSearchInput.value = savedPlace.search;
        productSearchInput.dispatchEvent(new Event("input"));
      }
      productListEl.scrollTop = savedPlace.list;
      // An error is shown at the top of the page, so stay there to see it.
      if (!document.querySelector(".hw-error-banner")) contentEl.scrollTop = savedPlace.page;
    }

    // Card payment - the same type-to-search picker as the session-start
    // page (see above), reused as-is via the generic /api/cards/search endpoint.
    function clearCardSelection() {
      checkoutCardIdInput.value = "";
      cardBalance = 0;
      cardAtMax = true;
      currentCardAmount = 0;
      checkoutCardAmountField.hidden = true;
      updateCardAmountBounds();
      updateCashDue();
      updateCardBalanceInfo();
    }

    function selectCheckoutCard(option) {
      checkoutCardIdInput.value = option.value;
      cardBalance = parseFloat(option.dataset.balance || "0");
      checkoutCardSearchInput.value = option.dataset.label || option.textContent;
      checkoutCardResults.hidden = true;
      checkoutCardAmountField.hidden = false;
      cardAtMax = true; // a freshly scanned/picked card pays as much of the total as it can, by default
      updateCardAmountBounds();
      updateCashDue();
      updateCardBalanceInfo();
    }

    // As on the session card (runCardSearch): a list only for typed text,
    // and none for text that has changed since.
    async function runCheckoutCardSearch(q) {
      if (!q) {
        checkoutCardResults.hidden = true;
        return;
      }
      try {
        const res = await fetch(`/api/cards/search?q=${encodeURIComponent(q)}`);
        if (!res.ok) return;
        const data = await res.json();
        if (checkoutCardSearchInput.value.trim() !== q || checkoutCardIdInput.value) return;
        checkoutCardResults.innerHTML = "";
        if (!data.cards || data.cards.length === 0) {
          const opt = document.createElement("option");
          opt.value = ""; // an option with no value attribute defaults .value to its own
          opt.textContent = "Няма намерени карти"; // text, which would otherwise read as a truthy "match"
          opt.disabled = true;
          checkoutCardResults.appendChild(opt);
        } else {
          data.cards.forEach((card) => {
            const opt = document.createElement("option");
            opt.value = card.id;
            opt.dataset.balance = card.balance;
            opt.dataset.label = card.label;
            opt.textContent = `${card.label} — баланс ${card.balance.toFixed(2)} €`;
            checkoutCardResults.appendChild(opt);
          });
        }
        checkoutCardResults.hidden = false;
      } catch (err) {
        // transient network hiccup - leave whatever results were already shown
      }
    }

    checkoutCardSearchInput.addEventListener("input", () => {
      if (checkoutCardIdInput.value) clearCardSelection();
      const q = checkoutCardSearchInput.value.trim();
      clearTimeout(cardSearchTimer);
      if (!q) checkoutCardResults.hidden = true;
      else cardSearchTimer = setTimeout(() => runCheckoutCardSearch(q), 200);
    });

    checkoutCardSearchInput.addEventListener("focus", () => {
      if (!checkoutCardIdInput.value) runCheckoutCardSearch(checkoutCardSearchInput.value.trim());
    });

    // Same barcode-scanner accommodation as the session-start card field:
    // swallow the scanner's trailing Enter and use it to select the scan's
    // (usually unambiguous) single match instead of letting it fall
    // through to some other default action on the page. If nothing
    // matches, it might be a product's barcode scanned while this field
    // happened to have focus - try that next, same as the opposite field.
    checkoutCardSearchInput.addEventListener("keydown", async (evt) => {
      if (evt.key !== "Enter") return;
      evt.preventDefault();
      clearTimeout(cardSearchTimer);
      const q = checkoutCardSearchInput.value.trim();
      if (!q) return;
      await runCheckoutCardSearch(q);
      const opts = checkoutCardResults.options;
      if (opts.length === 1 && opts[0].value) {
        selectCheckoutCard(opts[0]);
      } else if (addProductByExactBarcode(q)) {
        checkoutCardSearchInput.value = "";
        checkoutCardResults.hidden = true;
      }
    });

    checkoutCardResults.addEventListener("change", () => {
      const opt = checkoutCardResults.selectedOptions[0];
      if (opt && opt.value) selectCheckoutCard(opt);
    });

    checkoutCardAmountInput.addEventListener("input", (evt) => {
      // Only a real drag/keypress changes the preference - the synthetic
      // events updateCardAmountBounds/setCardAmount dispatch already set
      // cardAtMax themselves.
      if (evt.isTrusted) {
        currentCardAmount = parseFloat(checkoutCardAmountInput.value || "0");
        cardAtMax = currentCardAmount >= parseFloat(checkoutCardAmountInput.max);
      }
      updateCashDue();
      updateCardBalanceInfo();
    });

    const checkoutCashDueRow = document.getElementById("checkout-cash-due-row");
    if (checkoutCardAmountValue) {
      checkoutCardAmountValue.addEventListener("dblclick", () => setCardAmount(true));
    }
    if (checkoutCashDueRow) {
      checkoutCashDueRow.addEventListener("dblclick", () => setCardAmount(false));
    }

    // A scan with neither search field focused (e.g. right after adding
    // something to the basket, or before either field has been touched)
    // still works - same product-then-card fallback as the two fields above.
    captureCardScans(async (code) => {
      if (!addProductByExactBarcode(code)) await selectCardByExactNumber(code);
    });

    document.addEventListener("click", (evt) => {
      if (evt.target !== checkoutCardSearchInput && !checkoutCardResults.contains(evt.target)) {
        checkoutCardResults.hidden = true;
      }
    });

    checkoutSubmitBtn.addEventListener("click", () => {
      if (basket.size === 0) return;
      checkoutForm.innerHTML = "";
      basket.forEach((line) => {
        const pid = document.createElement("input");
        pid.type = "hidden";
        pid.name = cfg.hiddenFieldName;
        pid.value = line.id;
        checkoutForm.appendChild(pid);
        const qty = document.createElement("input");
        qty.type = "hidden";
        qty.name = "qty";
        qty.value = line.qty;
        checkoutForm.appendChild(qty);
      });
      const cid = document.createElement("input");
      cid.type = "hidden";
      cid.name = "card_id";
      cid.value = checkoutCardIdInput.value || "";
      checkoutForm.appendChild(cid);
      const camt = document.createElement("input");
      camt.type = "hidden";
      camt.name = "card_amount";
      camt.value = String(currentCardAmount || "0");
      checkoutForm.appendChild(camt);
      checkoutForm.submit();
    });

    renderBasket();
  }
  }

  initPosBasket({ searchId: "product-search", listId: "product-list", hiddenFieldName: "product_id" });
  initPosBasket({ searchId: "service-search", listId: "service-list", hiddenFieldName: "service_id" });

  // Shared chip-card result table - used by both the Studio test-read
  // panel and the Cards page's issue/recharge panel, so a card's full
  // detail (including the PSC and studio identity, needed for a chain of
  // studios sharing one PSC - see sales.py's _studio_note) always looks
  // the same wherever it's read.
  const CHIP_FIELD_LABELS = [
    ["client_name", "Име на клиента"],
    ["client_number", "Номер на клиента"],
    ["balance", "Баланс"],
    ["card_number", "Номер на картата"],
    ["studio_name", "Студио"],
    ["studio_number", "Номер на студиото"],
    ["psc", "PSC"],
    ["err_counter", "Брояч за грешки"],
    ["ok", "Статус"],
  ];

  function renderChipCardTableRows(tbody, card, knownName) {
    tbody.innerHTML = "";
    CHIP_FIELD_LABELS.forEach(([key, label]) => {
      let value = card[key];
      if (key === "client_name" && knownName) value = knownName;
      if (key === "balance") value = value === null ? "— (невалиден)" : `${value.toFixed(2)} €`;
      if (key === "client_number" || key === "card_number") value = value === null ? "— (не е зададен)" : value;
      if (key === "ok") value = value ? "OK" : "ГРЕШКА / заключена";
      const row = document.createElement("tr");
      const th = document.createElement("th");
      th.scope = "row";
      th.textContent = label;
      const td = document.createElement("td");
      td.textContent = value;
      row.append(th, td);
      tbody.appendChild(row);
    });
  }

  // The same table as on a barcode card's page (card_detail.html): what's
  // left in minutes on every bed, in total and per recharge.
  function renderChipMinutes(table, minutes, balance) {
    const fmt = (value) => (value === null ? "—" : value.toFixed(1).replace(/\.0$/, ""));
    const cell = (tag, text, small, title) => {
      const el = document.createElement(tag);
      el.textContent = text;
      if (small) {
        const smallEl = document.createElement("small");
        smallEl.textContent = small;
        el.append(" ", smallEl);
      }
      if (title) el.title = title;
      return el;
    };
    const row = (...cells) => {
      const tr = document.createElement("tr");
      tr.append(...cells);
      return tr;
    };
    const noPrice = (value) => (value === null ? "Няма зададена цена за този солариум" : "");
    const head = document.createElement("thead");
    head.append(row(
      cell("th", "Остатък в минути"), cell("th", "Сума"),
      ...minutes.beds.map((bed) => cell("th", bed.number, "", bed.number))
    ));
    const body = document.createElement("tbody");
    const total = row(
      cell("td", "Общо"), cell("td", `${balance.toFixed(2)} €`),
      ...minutes.beds.map((bed) => cell("td", fmt(bed.minutes), "", noPrice(bed.minutes)))
    );
    total.className = "card-minutes__total";
    body.append(total, ...minutes.lots.map((lot) => row(
      cell("td", lot.name || (lot.created_at ? "—" : "Друг остатък"),
        lot.created_at ? lot.created_at.slice(0, 10).split("-").reverse().join(".") : "",
        lot.created_at ? "" : "Не е от записано тук презареждане - по нормалната цена на солариума"),
      cell("td", `${lot.remaining_amount.toFixed(2)} €`),
      ...lot.beds.map((c) => cell("td", fmt(c.minutes),
        c.minutes === null ? "" : `${c.price.toFixed(2)} €/мин`, noPrice(c.minutes)))
    )));
    table.replaceChildren(head, body);
  }

  // Chip-card test read on the Studio page - lets staff confirm the
  // reader/card setup actually works before relying on it for payment.
  const chipTestReadBtn = document.getElementById("chip-test-read-btn");
  const chipTestResult = document.getElementById("chip-test-result");
  const chipTestResultBody = document.getElementById("chip-test-result-body");
  const chipTestError = document.getElementById("chip-test-error");
  const chipTestErrorText = document.getElementById("chip-test-error-text");

  if (chipTestReadBtn) {
    chipTestReadBtn.addEventListener("click", async () => {
      chipTestReadBtn.disabled = true;
      chipTestError.hidden = true;
      chipTestResult.hidden = true;
      try {
        const res = await fetch("/api/chipcard/read");
        const data = await res.json();
        if (!data.ok) {
          chipTestErrorText.textContent = data.error || "Грешка при четене.";
          chipTestError.hidden = false;
          return;
        }
        renderChipCardTableRows(chipTestResultBody, data.card, data.known && data.known.name);
        chipTestResult.hidden = false;
      } catch (err) {
        chipTestErrorText.textContent = "Мрежова грешка при четене на картата.";
        chipTestError.hidden = false;
      } finally {
        chipTestReadBtn.disabled = false;
      }
    });
  }

  // Chip card (Cards page): one "read" button drives both flows - a
  // blank/unregistered card gets the issue form, an already-issued one
  // gets the recharge form, decided by what comes back from the reader.
  // After a successful issue/recharge the page reloads (plain POST
  // +redirect, like every other form here) with a data-auto-refresh flag
  // on this button, so the full card detail reappears automatically
  // instead of staff having to press "read" again to see what just
  // changed.
  const chipCardReadBtn = document.getElementById("chip-card-read-btn");
  const chipCardError = document.getElementById("chip-card-error");
  const chipCardErrorText = document.getElementById("chip-card-error-text");
  const chipCardInfo = document.getElementById("chip-card-info");
  const chipMinutes = document.getElementById("chip-minutes");
  const chipCardInfoBody = document.getElementById("chip-card-info-body");
  const chipIssueForm = document.getElementById("chip-issue-form");
  const chipRechargeForm = document.getElementById("chip-recharge-form");
  const chipEditForm = document.getElementById("chip-edit-form");
  const chipClearForm = document.getElementById("chip-clear-form");
  const chipPrintHistoryLink = document.getElementById("chip-print-history-link");

  if (chipCardReadBtn) {
    async function readChipCard() {
      chipCardReadBtn.disabled = true;
      chipCardError.hidden = true;
      chipCardInfo.hidden = true;
      chipMinutes.hidden = true;
      chipIssueForm.hidden = true;
      chipRechargeForm.hidden = true;
      if (chipEditForm) chipEditForm.hidden = true;
      chipClearForm.hidden = true;
      if (chipPrintHistoryLink) chipPrintHistoryLink.hidden = true;
      try {
        const res = await fetch("/api/chipcard/read");
        const data = await res.json();
        if (!data.ok) {
          chipCardErrorText.textContent = data.error || "Грешка при четене.";
          chipCardError.hidden = false;
          return;
        }
        const card = data.card;
        renderChipCardTableRows(chipCardInfoBody, card, data.known && data.known.name);
        chipCardInfo.hidden = false;
        if (data.minutes) {
          renderChipMinutes(document.getElementById("chip-minutes-table"), data.minutes, card.balance);
          chipMinutes.hidden = false;
        }
        if (card.client_number === null) {
          chipIssueForm.hidden = false;
        } else {
          chipRechargeForm.hidden = false;
          chipRechargeForm.dataset.cardLabel = `чип карта №${card.client_number}`;
          chipRechargeForm.dispatchEvent(new Event("refill-label"));
          chipClearForm.hidden = false;
          if (chipEditForm) {
            chipEditForm.action = `/cards/chip/${card.client_number}/update`;
            const known = data.known || {};
            chipEditForm.elements.name.value = known.name || card.client_name || "";
            chipEditForm.elements.phone.value = known.phone || "";
            chipEditForm.elements.email.value = known.email || "";
            chipEditForm.elements.birthdate.value = known.birthdate || "";
            chipEditForm.elements.note.value = known.note || "";
            chipEditForm.hidden = false;
          }
          if (chipPrintHistoryLink) {
            const name = (data.known && data.known.name) || card.client_name || "";
            const phone = (data.known && data.known.phone) || "";
            const params = new URLSearchParams({
              client_number: card.client_number,
              studio_number: card.studio_number,
              name, phone,
            });
            chipPrintHistoryLink.href = `/cards/chip/print?${params}`;
            chipPrintHistoryLink.hidden = false;
          }
        }
      } catch (err) {
        chipCardErrorText.textContent = "Мрежова грешка при четене на картата.";
        chipCardError.hidden = false;
      } finally {
        chipCardReadBtn.disabled = false;
      }
    }

    chipCardReadBtn.addEventListener("click", readChipCard);
    if (chipCardReadBtn.dataset.autoRefresh === "true") {
      readChipCard();
    }
  }
})();
