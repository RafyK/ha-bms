/* Home Energy Manager (HEMS) Ingress Frontend
 * Uses strictly relative API paths ("api/...") so Home Assistant Ingress
 * (/api/hassio_ingress/<token>/) and direct port access both work identically.
 */

let currentState = null;
let scheduleZoom = "current"; // "current" | "7d" | "14d"

function $(id) {
  return document.getElementById(id);
}

function fmtW(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  const n = Math.round(Number(val));
  if (Math.abs(n) >= 1000) return `${(n / 1000).toFixed(2)} kW`;
  return `${n} W`;
}

function fmtEur(val, digits = 3) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  return `€${Number(val).toFixed(digits)}`;
}

function fmtHours(h) {
  if (h === null || h === undefined) return "—";
  const n = Number(h);
  if (n < 24) return `${n.toFixed(1)} h`;
  const days = Math.floor(n / 24);
  const rem = Math.round(n - days * 24);
  return rem > 0 ? `${days}d ${rem}h` : `${days}d`;
}

function fmtDateTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    weekday: "short",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function bracketPillClass(bracket) {
  switch (bracket) {
    case "negative_buy": return "pill-emerald";
    case "negative_sell": return "pill-amber";
    case "cheap": return "pill-sky";
    case "peak": return "pill-rose";
    default: return "pill-neutral";
  }
}

function depStatusPill(status) {
  const map = {
    ready: ["Ready", "pill-emerald"],
    scheduled: ["Charging Planned", "pill-sky"],
    deferred_cheap_future: ["Waiting Cheaper Window", "pill-violet"],
    urgent: ["Urgent Boost", "pill-rose"],
    away: ["Car Away Now", "pill-amber"],
    insufficient: ["Short Range", "pill-rose"],
  };
  const [label, cls] = map[status] || [status || "Pending", "pill-neutral"];
  return `<span class="pill ${cls}">${label}</span>`;
}

async function apiFetch(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!resp.ok) {
    const txt = await resp.text();
    throw new Error(`${resp.status}: ${txt}`);
  }
  return resp.json();
}

function render(state) {
  currentState = state;
  const live = state.live || {};
  const mkt = state.market || {};
  const sb = state.solarbank || {};
  const ev = state.easee || {};
  const gr = state.growatt || {};

  // Header status
  const connMap = {
    supervisor: ["Supervisor API", "pill-emerald"],
    external_token: ["HA API Token", "pill-sky"],
    demo: ["Demo Mode", "pill-violet"],
    unauthenticated: ["No HA Token", "pill-rose"],
  };
  const [connText, connCls] = connMap[state.connection_mode] || [state.connection_mode || "Unknown", "pill-neutral"];
  const connBadge = $("conn-badge");
  connBadge.textContent = connText;
  connBadge.className = `pill ${connCls}`;

  $("dryrun-badge").classList.toggle("hidden", !state.dry_run);
  $("last-updated").textContent = state.timestamp ? state.timestamp.replace("T", " ") : "—";
  $("next-run").textContent = state.next_run_at ? state.next_run_at.slice(11, 19) : "—";

  const errBanner = $("error-banner");
  if (state.ha_error) {
    errBanner.textContent = state.ha_error;
    errBanner.classList.remove("hidden");
  } else {
    errBanner.classList.add("hidden");
  }

  // Quick controls
  $("ctl-battery").checked = Boolean(sb.enabled);
  $("ctl-ev").checked = Boolean(ev.enabled);
  $("ctl-saldering").checked = Boolean(state.saldering_active);
  $("ctl-dryrun").checked = Boolean(state.dry_run);
  $("ctl-phase-mode").value = ev.phase_mode || "Auto";
  $("ctl-single-phase").value = ev.single_phase || "L1";

  // Live Energy Flow
  $("m-inverter-w").textContent = fmtW(live.inverter_w);
  $("m-local-load-w").textContent = fmtW(live.local_load_w);
  $("m-grid-import-w").textContent = fmtW(live.grid_import_w);
  $("m-grid-export-w").textContent = fmtW(live.grid_export_w);
  $("m-surplus-w").textContent = fmtW(live.total_solar_surplus_w);
  $("m-leftover-w").textContent = fmtW(live.leftover_solar_w);
  $("m-growatt-pct").textContent = `${gr.target_rate_pct ?? 100}%${gr.curtailing ? " (Curtailing)" : ""}`;

  const grBadge = $("growatt-badge");
  grBadge.textContent = gr.curtailing ? `Curtailing ${gr.target_rate_pct}%` : `Inverter ${gr.target_rate_pct ?? 100}%`;
  grBadge.className = `pill ${gr.curtailing ? "pill-amber" : "pill-emerald"}`;

  // Prices & Forecast
  const brBadge = $("bracket-badge");
  brBadge.textContent = (mkt.bracket || "unknown").replace("_", " ");
  brBadge.className = `pill ${bracketPillClass(mkt.bracket)}`;

  $("m-buy-price").textContent = fmtEur(mkt.buy_price);
  $("m-sell-price").textContent = fmtEur(mkt.sell_price);
  $("m-p10-p20").textContent = `${fmtEur(mkt.p10_threshold)} / ${fmtEur(mkt.p20_threshold)}`;
  const fc = mkt.forecast || {};
  $("m-solar-days").textContent = `${fc.today_remaining_kwh ?? 0} / ${fc.tomorrow_total_kwh ?? 0} kWh`;
  $("m-price-source").textContent = (mkt.price_source || "unknown").toUpperCase();
  $("m-tom-status").textContent = mkt.tomorrow_is_cloned ? "Waiting (Cloned)" : "Confirmed";
  $("m-solar-avg").textContent = `${fc.avg_daily_kwh ?? 0} kWh/d${mkt.winter_low_solar ? " (Winter Low)" : ""}`;

  // Home Battery
  const battBadge = $("batt-mode-badge");
  battBadge.textContent = (sb.mode || "idle").replaceAll("_", " ");
  battBadge.className = `pill ${
    sb.applied_direction === "charge" ? "pill-emerald" :
    sb.applied_direction === "discharge" ? "pill-amber" : "pill-neutral"
  }`;
  $("m-batt-soc").textContent = `${sb.soc ?? 0}%`;
  const capKwh = sb.capacity_wh ? `${(sb.capacity_wh / 1000).toFixed(1)} kWh` : "";
  const capSrc = sb.capacity_source && sb.capacity_source.startsWith("entity:") ? "entity" : "config";
  const maxC = sb.max_charge_w ? `+${Math.round(sb.max_charge_w)}W` : "";
  const maxD = sb.max_discharge_w ? `-${Math.round(sb.max_discharge_w)}W` : "";
  $("m-batt-cap").textContent = capKwh ? `(${capKwh} ${capSrc}${maxC ? ` · ${maxC}/${maxD}` : ""})` : "";
  $("m-batt-bar").style.width = `${Math.max(0, Math.min(100, sb.soc || 0))}%`;
  $("m-batt-action").textContent = sb.applied_direction ? `${sb.applied_direction} @ ${fmtW(sb.applied_power)}` : "Idle (0 W)";
  const rteVal = sb.round_trip_eff_pct != null ? `${sb.round_trip_eff_pct}%` : "—";
  const rteSrc = sb.rte_source ? ` (${sb.rte_source})` : "";
  $("m-batt-rte").textContent = `${rteVal}${rteSrc}`;
  $("m-batt-avg-price").textContent = sb.avg_charge_price ? fmtEur(sb.avg_charge_price) : "—";
  $("m-batt-next-low").textContent = sb.next_low_hour || "None";
  $("m-batt-horizon").textContent = sb.horizon_end || "—";
  $("m-batt-zb").textContent = sb.zonnebonus_on_battery_export === false ? "Solar Only" : "Full Sell (06–22)";

  // EV Charger
  const evBadge = $("ev-mode-badge");
  evBadge.textContent = (ev.mode || "idle").replaceAll("_", " ");
  evBadge.className = `pill ${
    ev.is_urgent ? "pill-rose" :
    ev.command === "start" ? "pill-sky" :
    ev.plugged_in ? "pill-neutral" : "pill-amber"
  }`;
  $("m-ev-soc").textContent = `${ev.soc ?? 0}% (Limit ${ev.charge_limit_soc ?? 90}%)`;
  $("m-ev-raw-soc").textContent = ev.raw_soc !== ev.soc ? `(raw ${ev.raw_soc}%)` : "";
  $("m-ev-bar").style.width = `${Math.max(0, Math.min(100, ev.soc || 0))}%`;
  $("m-ev-limit-marker").style.left = `${Math.max(0, Math.min(100, ev.charge_limit_soc || 90))}%`;
  $("m-ev-plug-range").textContent = `${ev.plugged_in ? (ev.is_charging ? "Charging" : "Plugged In") : "Unplugged"} · ${ev.rated_range_km ?? "—"} km`;
  const lim = ev.limits || [0, 0, 0];
  $("m-ev-limits").textContent = `${lim.join("/")} A (${fmtW(ev.commanded_w || 0)})`;
  $("m-ev-next-charge").textContent = ev.car_next_charge_hour || "None";
  $("m-ev-planned").textContent = `${ev.car_planned_kwh ?? 0} kWh (${fmtEur(ev.car_est_cost_eur || 0, 2)})`;

  renderDepartures(state.departures || [], state.departure_impacts || []);
  renderScheduleSection();
  renderDiagnostics(state.resolved_entities || [], state.recent_actions || []);
}

function getZoomedScheduleRows() {
  if (!currentState) return [];
  if (scheduleZoom === "current") {
    return currentState.schedule_rows || [];
  }
  const extended = currentState.extended_schedule_rows || currentState.schedule_rows || [];
  const limitHours = scheduleZoom === "7d" ? 168 : 336;
  return extended.slice(0, limitHours);
}

function renderScheduleSection() {
  if (!currentState) return;
  const rows = getZoomedScheduleRows();
  const mkt = currentState.market || {};
  const sub = $("schedule-subtitle");
  if (scheduleZoom === "current") {
    sub.textContent = "Combined Battery DP + EV Charging + Solar Forecast + Car Away Windows (confirmed Day-Ahead hours).";
  } else if (scheduleZoom === "7d") {
    sub.textContent = `7-Day Outlook (${rows.length}h): Confirmed Day-Ahead + calibrated EUPP Buy/Sell forecast + 7-day Solcast + planned EV & recurring departures.`;
  } else {
    sub.textContent = `14-Day Outlook (${rows.length}h): Confirmed Day-Ahead + calibrated EUPP Buy/Sell forecast + Solcast + planned EV & recurring departures.`;
  }
  renderChart(rows, mkt.p10_threshold, mkt.p20_threshold, scheduleZoom);
  renderScheduleTable(rows);
}

function renderDepartures(departures, impacts) {
  const container = $("departures-list");
  const impactById = {};
  for (const imp of impacts) impactById[imp.id] = imp;

  if (!departures.length) {
    container.innerHTML = `
      <div class="empty-state">
        No car departures scheduled yet. Click <strong>+ Add Departure</strong> to schedule a trip, or <strong>Import HA Helpers</strong> to migrate slots from your existing Lovelace Card.
      </div>`;
    return;
  }

  container.innerHTML = departures.map((dep) => {
    const imp = impactById[dep.id];
    const title = dep.label || "Scheduled Departure";
    const statusHtml = !dep.active
      ? `<span class="pill pill-neutral">Inactive</span>`
      : imp ? depStatusPill(imp.status) : `<span class="pill pill-neutral">Scheduled</span>`;

    const impactHtml = imp ? `
      <div class="dep-impact">
        <span>In: <strong>${fmtHours(imp.hours_until)}</strong></span>
        <span>Trip: <strong>${imp.trip_kwh} kWh</strong></span>
        <span>Need SoC: <strong>${imp.required_soc_pct}%</strong></span>
        <span>Projected: <strong>${imp.projected_soc_pct}%</strong></span>
        ${imp.planned_da_kwh > 0 ? `<span>Planned Now/DA: <strong>${imp.planned_da_kwh} kWh</strong></span>` : ""}
        ${imp.deferred_trend_kwh > 0 ? `<span>Deferred (EUPP): <strong>${imp.deferred_trend_kwh} kWh</strong></span>` : ""}
        ${imp.est_grid_cost_eur > 0 ? `<span>Est. Cost: <strong>${fmtEur(imp.est_grid_cost_eur, 2)}</strong></span>` : ""}
      </div>` : "";

    return `
      <div class="dep-card ${dep.active ? "" : "inactive"}">
        <div class="dep-top">
          <div>
            <div class="dep-title">${escapeHtml(title)}</div>
            <div class="dep-when">${fmtDateTime(dep.departure_time)}</div>
          </div>
          ${statusHtml}
        </div>
        <div class="dep-stats">
          <div><span>Distance</span><strong>${dep.distance_km} km</strong></div>
          <div><span>Away</span><strong>${fmtHours(dep.duration_hours)}</strong></div>
          <div><span>Repeat</span><strong>${dep.recurrence}</strong></div>
        </div>
        ${impactHtml}
        <div class="dep-footer">
          <button class="btn btn-sm btn-secondary" onclick="toggleDepActive('${dep.id}', ${!dep.active})">
            ${dep.active ? "Pause" : "Activate"}
          </button>
          <div>
            <button class="btn btn-sm btn-secondary" onclick="editDeparture('${dep.id}')">Edit</button>
            <button class="btn btn-sm btn-danger" onclick="removeDeparture('${dep.id}')">Remove</button>
          </div>
        </div>
      </div>`;
  }).join("");
}

function buildStepPath(rows, padL, colW, yFn, valueFn) {
  if (!rows.length) return "";
  let d = "";
  rows.forEach((r, i) => {
    const x0 = padL + i * colW;
    const x1 = x0 + colW;
    const y = yFn(valueFn(r)).toFixed(2);
    if (i === 0) {
      d += `M${x0},${y} H${x1}`;
    } else {
      d += ` V${y} H${x1}`;
    }
  });
  return d;
}

function formatHourRange(row) {
  const startH = parseInt((row.hour_label || "00:00").slice(0, 2), 10);
  const endH = Number.isNaN(startH) ? "" : `${String((startH + 1) % 24).padStart(2, "0")}:00`;
  return endH ? `${row.day} ${row.hour_label}–${endH}` : row.time;
}

function renderChart(rows, p10, p20, zoom = "current") {
  const box = $("schedule-chart");
  const tooltip = $("chart-tooltip");
  if (tooltip) tooltip.classList.add("hidden");

  if (!rows.length) {
    box.innerHTML = `<div class="muted" style="padding:18px;text-align:center;">No confirmed schedule rows available yet.</div>`;
    return;
  }

  const isMultiDay = zoom !== "current";
  const colW = zoom === "14d"
    ? Math.max(4, Math.floor(1240 / rows.length))
    : zoom === "7d"
    ? Math.max(7, Math.floor(1180 / rows.length))
    : Math.max(28, Math.floor(960 / rows.length));
  const padL = 46;
  const padR = 46;
  const padT = 18;
  const padB = 34;
  const plotW = rows.length * colW;
  const plotH = 190;
  const width = padL + plotW + padR;
  const height = padT + plotH + padB;

  const prices = [];
  rows.forEach((r) => {
    prices.push(r.buy_price);
    if (r.sell_price != null) prices.push(r.sell_price);
  });
  if (p10 != null) prices.push(p10);
  if (p20 != null) prices.push(p20);
  const minP = Math.min(0, ...prices);
  const maxP = Math.max(0.35, ...prices) * 1.08;
  const maxW = Math.max(3000, ...rows.map((r) => Math.max(r.solar_w, Math.abs(r.batt_w), r.car_w))) * 1.05;

  const yPrice = (p) => padT + plotH - ((p - minP) / Math.max(0.01, maxP - minP)) * plotH;
  const yPower = (w) => padT + plotH - (Math.max(0, w) / maxW) * plotH;

  let svg = `<svg id="schedule-svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" xmlns="http://www.w3.org/2000/svg">`;

  // Horizontal grid lines
  for (let i = 0; i <= 4; i++) {
    const y = padT + (plotH / 4) * i;
    const pVal = maxP - ((maxP - minP) / 4) * i;
    const wVal = maxW * (1 - i / 4);
    svg += `<line x1="${padL}" y1="${y}" x2="${padL + plotW}" y2="${y}" stroke="#263244" stroke-width="1"/>`;
    svg += `<text x="${padL - 5}" y="${y + 4}" fill="#93a3b8" font-size="10" text-anchor="end">€${pVal.toFixed(2)}</text>`;
    svg += `<text x="${padL + plotW + 5}" y="${y + 4}" fill="#93a3b8" font-size="10">${(wVal / 1000).toFixed(1)}kW</text>`;
  }

  // Zero-price reference line when negative sell/buy prices appear
  if (minP < 0) {
    const y0 = yPrice(0);
    svg += `<line x1="${padL}" y1="${y0}" x2="${padL + plotW}" y2="${y0}" stroke="#64748b" stroke-dasharray="3 3" stroke-width="1"/>`;
  }

  // P10 threshold line
  if (p10 != null) {
    const yp10 = yPrice(p10);
    svg += `<line x1="${padL}" y1="${yp10}" x2="${padL + plotW}" y2="${yp10}" stroke="#34d399" stroke-dasharray="4 3" stroke-width="1"/>`;
  }

  // Day boundaries & DA -> EUPP transition marker
  let firstForecastIdx = -1;
  rows.forEach((r, i) => {
    const x = padL + i * colW;
    if (firstForecastIdx === -1 && r.is_confirmed_da === false) {
      firstForecastIdx = i;
    }
    if (isMultiDay && (i === 0 || r.hour_label === "00:00")) {
      if (i > 0) {
        svg += `<line x1="${x}" y1="${padT}" x2="${x}" y2="${padT + plotH}" stroke="#2c3a4f" stroke-width="1"/>`;
      }
      svg += `<text x="${x + 3}" y="${padT + plotH + 16}" fill="#cbd5e1" font-size="10" font-weight="600">${r.day}</text>`;
    }
  });
  if (firstForecastIdx > 0) {
    const fx = padL + firstForecastIdx * colW;
    svg += `<rect x="${fx}" y="${padT}" width="${padL + plotW - fx}" height="${plotH}" fill="rgba(148,163,184,0.04)"/>`;
    svg += `<line x1="${fx}" y1="${padT}" x2="${fx}" y2="${padT + plotH}" stroke="#94a3b8" stroke-dasharray="4 3" stroke-width="1.2"/>`;
    svg += `<text x="${fx + 4}" y="${padT + 11}" fill="#94a3b8" font-size="9">EUPP Forecast →</text>`;
  }

  // Bars & Away background
  rows.forEach((r, i) => {
    const x = padL + i * colW;
    if (r.car_away) {
      svg += `<rect x="${x}" y="${padT}" width="${colW}" height="${plotH}" fill="rgba(251,113,133,0.14)"/>`;
    }
    if (isMultiDay) {
      const bw = Math.max(1.5, colW - 1);
      if (r.solar_w > 0) {
        const y = yPower(r.solar_w);
        svg += `<rect x="${x}" y="${y}" width="${bw}" height="${padT + plotH - y}" fill="#fbbf24" opacity="0.48"/>`;
      }
      if (r.batt_w !== 0) {
        const y = yPower(Math.abs(r.batt_w));
        const color = r.batt_w > 0 ? "#34d399" : "#fb7185";
        svg += `<rect x="${x}" y="${y}" width="${bw}" height="${padT + plotH - y}" fill="${color}" opacity="0.75"/>`;
      }
      if (r.car_w > 0) {
        const y = yPower(r.car_w);
        svg += `<rect x="${x}" y="${y}" width="${bw}" height="${padT + plotH - y}" fill="#a78bfa" opacity="${r.car_is_trend_plan ? "0.65" : "0.9"}"/>`;
      }
    } else {
      const bw = Math.max(4, Math.floor((colW - 6) / 3));
      if (r.solar_w > 0) {
        const y = yPower(r.solar_w);
        svg += `<rect x="${x + 2}" y="${y}" width="${bw}" height="${padT + plotH - y}" fill="#fbbf24" opacity="0.65"/>`;
      }
      if (r.batt_w !== 0) {
        const y = yPower(Math.abs(r.batt_w));
        const color = r.batt_w > 0 ? "#34d399" : "#fb7185";
        svg += `<rect x="${x + 2 + bw}" y="${y}" width="${bw}" height="${padT + plotH - y}" fill="${color}" opacity="0.85"/>`;
      }
      if (r.car_w > 0) {
        const y = yPower(r.car_w);
        svg += `<rect x="${x + 2 + bw * 2}" y="${y}" width="${bw}" height="${padT + plotH - y}" fill="#a78bfa" opacity="0.9"/>`;
      }
      // Tick label anchored at exact hour start (x) where discrete step jumps
      if (i % 2 === 0 || rows.length <= 18) {
        svg += `<line x1="${x}" y1="${padT + plotH}" x2="${x}" y2="${padT + plotH + 4}" stroke="#475569" stroke-width="1"/>`;
        svg += `<text x="${x + 2}" y="${padT + plotH + 14}" fill="#93a3b8" font-size="9" text-anchor="start">${r.hour_label}</text>`;
        if (r.hour_label === "00:00" || i === 0) {
          svg += `<text x="${x + 2}" y="${padT + plotH + 26}" fill="#cbd5e1" font-size="9" font-weight="700" text-anchor="start">${r.day}</text>`;
        }
      }
    }
  });

  // Discrete solid Sell € step line (teal)
  const sellPath = buildStepPath(rows, padL, colW, yPrice, (r) => r.sell_price ?? 0);
  svg += `<path fill="none" stroke="#2dd4bf" stroke-width="${isMultiDay ? "1.6" : "2.1"}" stroke-linejoin="miter" d="${sellPath}"/>`;

  // Discrete solid Buy € step line (sky blue)
  const buyPath = buildStepPath(rows, padL, colW, yPrice, (r) => r.buy_price);
  svg += `<path fill="none" stroke="#38bdf8" stroke-width="${isMultiDay ? "1.8" : "2.2"}" stroke-linejoin="miter" d="${buyPath}"/>`;

  // Dynamic hover/touch highlight elements
  svg += `<rect id="chart-col-hl" x="${padL}" y="${padT}" width="${colW}" height="${plotH}" fill="rgba(56,189,248,0.14)" style="display:none;pointer-events:none"/>`;
  svg += `<line id="chart-crosshair" x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + plotH}" stroke="#94a3b8" stroke-dasharray="3 3" stroke-width="1" style="display:none;pointer-events:none"/>`;
  svg += `<circle id="chart-dot-sell" cx="0" cy="0" r="4.2" fill="#2dd4bf" stroke="#0f141c" stroke-width="1.5" style="display:none;pointer-events:none"/>`;
  svg += `<circle id="chart-dot-buy" cx="0" cy="0" r="4.5" fill="#38bdf8" stroke="#0f141c" stroke-width="1.5" style="display:none;pointer-events:none"/>`;

  // Transparent full-plot hit layer for smooth mouse + touch scrubbing
  svg += `<rect id="chart-hit" x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="transparent"/>`;
  svg += `</svg>`;
  box.innerHTML = svg;

  bindChartInteractions(box, rows, { padL, padT, colW, plotW, plotH, width, yPrice });
}

function bindChartInteractions(box, rows, meta) {
  const svg = box.querySelector("#schedule-svg");
  const tooltip = $("chart-tooltip");
  if (!svg || !tooltip) return;

  const colHl = svg.querySelector("#chart-col-hl");
  const crosshair = svg.querySelector("#chart-crosshair");
  const dotBuy = svg.querySelector("#chart-dot-buy");
  const dotSell = svg.querySelector("#chart-dot-sell");
  const wrap = box.parentElement;

  let touchStartX = 0;
  let touchStartY = 0;

  function showAtClientX(clientX) {
    const svgRect = svg.getBoundingClientRect();
    if (!svgRect.width) return;
    const scaleX = meta.width / svgRect.width;
    const svgX = (clientX - svgRect.left) * scaleX;
    const idx = Math.max(0, Math.min(rows.length - 1, Math.floor((svgX - meta.padL) / meta.colW)));
    const r = rows[idx];
    if (!r) return;

    const x0 = meta.padL + idx * meta.colW;
    const cx = x0 + meta.colW / 2;
    const cyBuy = meta.yPrice(r.buy_price);
    const cySell = meta.yPrice(r.sell_price ?? 0);

    colHl.setAttribute("x", String(x0));
    colHl.style.display = "block";
    crosshair.setAttribute("x1", String(cx));
    crosshair.setAttribute("x2", String(cx));
    crosshair.style.display = "block";
    dotSell.setAttribute("cx", String(cx));
    dotSell.setAttribute("cy", String(cySell));
    dotSell.style.display = "block";
    dotBuy.setAttribute("cx", String(cx));
    dotBuy.setAttribute("cy", String(cyBuy));
    dotBuy.style.display = "block";

    const battText = r.batt_w > 0
      ? `<span class="text-emerald">+${r.batt_w} W (${r.batt_mode})</span>`
      : r.batt_w < 0
      ? `<span class="text-rose">${r.batt_w} W</span>`
      : `<span class="muted">0 W</span>`;

    const evText = r.car_away
      ? `<span class="text-amber">Away: ${escapeHtml(r.car_away_label)}</span>`
      : r.car_w > 0
      ? `<span class="text-violet">+${r.car_w} W${r.car_is_trend_plan ? " (EUPP)" : ""}</span>`
      : `<span class="muted">0 W</span>`;

    tooltip.innerHTML = `
      <div class="tt-head">
        <span class="tt-time">${escapeHtml(formatHourRange(r))}${r.is_confirmed_da === false ? " · EUPP" : ""}</span>
        <span class="pill ${bracketPillClass(r.bracket)}">${escapeHtml(r.bracket.replace("_", " "))}</span>
      </div>
      <div class="tt-grid">
        <span class="tt-label">Buy</span><span class="tt-val text-sky">${fmtEur(r.buy_price)}</span>
        <span class="tt-label">Sell</span><span class="tt-val" style="color:#2dd4bf">${fmtEur(r.sell_price)}</span>
        <span class="tt-label">Solar</span><span class="tt-val text-amber">${r.solar_w} W</span>
        <span class="tt-label">Battery</span><span class="tt-val">${battText}</span>
        ${r.batt_soc_pct != null ? `<span class="tt-label">Batt SoC</span><span class="tt-val">${r.batt_soc_pct}%</span>` : ""}
        <span class="tt-label">EV</span><span class="tt-val">${evText}</span>
      </div>`;
    tooltip.classList.remove("hidden");

    // Position tooltip inside .chart-wrap without clipping off screen edges
    const wrapRect = wrap.getBoundingClientRect();
    const ttW = tooltip.offsetWidth || 210;
    const relX = clientX - wrapRect.left;
    let left = relX + 14;
    if (left + ttW > wrapRect.width - 8) {
      left = relX - ttW - 14;
    }
    left = Math.max(8, Math.min(wrapRect.width - ttW - 8, left));
    tooltip.style.left = `${left}px`;
  }

  function hideTooltip() {
    colHl.style.display = "none";
    crosshair.style.display = "none";
    dotBuy.style.display = "none";
    dotSell.style.display = "none";
    tooltip.classList.add("hidden");
  }

  svg.addEventListener("mousemove", (e) => showAtClientX(e.clientX));
  svg.addEventListener("mouseleave", hideTooltip);
  svg.addEventListener("click", (e) => showAtClientX(e.clientX));

  svg.addEventListener("touchstart", (e) => {
    if (!e.touches.length) return;
    touchStartX = e.touches[0].clientX;
    touchStartY = e.touches[0].clientY;
    showAtClientX(e.touches[0].clientX);
  }, { passive: true });

  svg.addEventListener("touchmove", (e) => {
    if (!e.touches.length) return;
    const dx = Math.abs(e.touches[0].clientX - touchStartX);
    const dy = Math.abs(e.touches[0].clientY - touchStartY);
    if (dx > dy) {
      showAtClientX(e.touches[0].clientX);
    }
  }, { passive: true });

  // Tap outside chart dismisses active tooltip on phone
  if (!window._hemsTooltipDocBound) {
    window._hemsTooltipDocBound = true;
    document.addEventListener("touchstart", (e) => {
      const wrapEl = document.querySelector(".chart-wrap");
      const ttEl = $("chart-tooltip");
      if (wrapEl && ttEl && !wrapEl.contains(e.target)) {
        ttEl.classList.add("hidden");
        const curSvg = document.querySelector("#schedule-svg");
        if (curSvg) {
          curSvg.querySelectorAll("#chart-col-hl,#chart-crosshair,#chart-dot-buy,#chart-dot-sell").forEach((el) => {
            el.style.display = "none";
          });
        }
      }
    }, { passive: true });
  }
}

function renderScheduleTable(rows) {
  const tbody = $("schedule-tbody");
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center;">No schedule rows available.</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map((r, idx) => {
    const battText = r.batt_w > 0
      ? `<span class="text-emerald">+${r.batt_w} W</span> <small class="muted">(${r.batt_mode})</small>`
      : r.batt_w < 0
      ? `<span class="text-rose">${r.batt_w} W</span>`
      : `<span class="muted">0 W</span>`;

    let carText = `<span class="muted">0 W</span>`;
    if (r.car_away) {
      carText = `<span class="pill pill-amber">Away: ${escapeHtml(r.car_away_label)}</span>`;
    } else if (r.car_w > 0) {
      const split = r.car_is_trend_plan ? ` (EUPP plan)` :
                    r.car_solar_w > 0 && r.car_grid_w > 0 ? ` (${r.car_solar_w}S+${r.car_grid_w}G)` :
                    r.car_solar_w > 0 ? ` (solar)` : ` (grid)`;
      carText = `<span class="text-violet">+${r.car_w} W</span><small class="muted">${split}</small>`;
    }

    const forecastTag = r.is_confirmed_da === false ? ` <span class="pill pill-neutral">EUPP</span>` : "";

    return `
      <tr class="${idx === 0 ? "row-now" : ""} ${r.car_away ? "row-away" : ""}">
        <td><strong>${r.time}</strong>${idx === 0 ? ` <span class="pill pill-sky">Now</span>` : ""}${forecastTag}</td>
        <td><span class="pill ${bracketPillClass(r.bracket)}">${r.bracket.replace("_", " ")}</span></td>
        <td>${fmtEur(r.buy_price)}</td>
        <td>${fmtEur(r.sell_price)}</td>
        <td>${r.solar_w > 0 ? `<span class="text-amber">${r.solar_w} W</span>` : `<span class="muted">0 W</span>`}</td>
        <td>${battText}</td>
        <td>${r.batt_soc_pct != null ? `${r.batt_soc_pct}%` : "—"}</td>
        <td>${carText}</td>
      </tr>`;
  }).join("");
}

function renderDiagnostics(entities, actions) {
  const okCount = entities.filter((e) => e.ok).length;
  const pill = $("diag-health-pill");
  pill.textContent = `${okCount} / ${entities.length} entities OK`;
  pill.className = `pill ${okCount === entities.length ? "pill-emerald" : "pill-amber"}`;

  $("entities-tbody").innerHTML = entities.map((e) => `
    <tr>
      <td>${escapeHtml(e.group)}</td>
      <td>${escapeHtml(e.label)}</td>
      <td><code>${escapeHtml(e.entity_id)}</code></td>
      <td>
        <span class="pill ${e.ok ? "pill-emerald" : "pill-rose"}">${escapeHtml(String(e.state))}${e.unit ? " " + escapeHtml(e.unit) : ""}</span>
      </td>
    </tr>`).join("");

  const logBox = $("actions-log");
  if (!actions.length) {
    logBox.innerHTML = `<div class="muted">No service calls needed on the last tick.</div>`;
  } else {
    logBox.innerHTML = actions.map((a) => `
      <div class="action-entry">
        <div>
          <span class="pill ${a.dry_run ? "pill-amber" : "pill-emerald"}">${a.dry_run ? "DRY-RUN" : "SENT"}</span>
          <strong>${escapeHtml(a.service)}</strong>
          <span class="muted">${escapeHtml(a.reason || "")}</span>
        </div>
        <div class="muted" style="margin-top:4px;">${escapeHtml(JSON.stringify(a.data))}</div>
      </div>`).join("");
  }
}

function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

// ---- Departure Form Handlers ----

function openDepForm(dep = null) {
  const form = $("dep-form");
  form.classList.remove("hidden");
  if (dep) {
    $("dep-id").value = dep.id;
    $("dep-label").value = dep.label || "";
    $("dep-time").value = (dep.departure_time || "").slice(0, 16);
    $("dep-distance").value = dep.distance_km ?? 100;
    $("dep-duration").value = dep.duration_hours ?? 8;
    $("dep-recurrence").value = dep.recurrence || "None";
    $("dep-active").checked = Boolean(dep.active);
    $("btn-save-dep").textContent = "Update Departure";
  } else {
    const def = new Date(Date.now() + 12 * 3600 * 1000);
    def.setMinutes(0, 0, 0);
    const localIso = new Date(def.getTime() - def.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    $("dep-id").value = "";
    $("dep-label").value = "";
    $("dep-time").value = localIso;
    $("dep-distance").value = 100;
    $("dep-duration").value = 8;
    $("dep-recurrence").value = "None";
    $("dep-active").checked = true;
    $("btn-save-dep").textContent = "Save Departure";
  }
}

function closeDepForm() {
  $("dep-form").classList.add("hidden");
}

window.editDeparture = function (depId) {
  const dep = (currentState?.departures || []).find((d) => d.id === depId);
  if (dep) openDepForm(dep);
};

window.toggleDepActive = async function (depId, active) {
  try {
    const res = await apiFetch(`api/departures/${depId}`, {
      method: "PUT",
      body: JSON.stringify({ active }),
    });
    render(res.status);
  } catch (err) {
    alert(`Failed to update departure: ${err.message}`);
  }
};

window.removeDeparture = async function (depId) {
  if (!confirm("Remove this departure?")) return;
  try {
    const res = await apiFetch(`api/departures/${depId}`, { method: "DELETE" });
    render(res.status);
  } catch (err) {
    alert(`Failed to remove departure: ${err.message}`);
  }
};

async function pushOverride(patch) {
  try {
    const res = await apiFetch("api/overrides", {
      method: "POST",
      body: JSON.stringify(patch),
    });
    render(res);
  } catch (err) {
    alert(`Failed to save toggle: ${err.message}`);
  }
}

async function loadStatus() {
  try {
    const state = await apiFetch("api/status");
    render(state);
  } catch (err) {
    $("error-banner").textContent = `Could not load status: ${err.message}`;
    $("error-banner").classList.remove("hidden");
  }
}

document.addEventListener("DOMContentLoaded", () => {
  $("btn-run-now").addEventListener("click", async () => {
    const btn = $("btn-run-now");
    btn.disabled = true;
    btn.textContent = "Running…";
    try {
      const state = await apiFetch("api/run", { method: "POST" });
      render(state);
    } catch (err) {
      alert(`Run failed: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "↻ Run Now";
    }
  });

  $("btn-add-dep").addEventListener("click", () => openDepForm(null));
  $("btn-cancel-dep").addEventListener("click", closeDepForm);

  $("btn-import-ha").addEventListener("click", async () => {
    try {
      const res = await apiFetch("api/departures/import-ha", { method: "POST" });
      render(res.status);
      alert(`Imported ${res.imported} active departure(s) from Home Assistant helpers.`);
    } catch (err) {
      alert(`Import failed: ${err.message}`);
    }
  });

  $("dep-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const depId = $("dep-id").value.trim();
    const payload = {
      label: $("dep-label").value.trim(),
      departure_time: $("dep-time").value,
      distance_km: Number($("dep-distance").value),
      duration_hours: Number($("dep-duration").value),
      recurrence: $("dep-recurrence").value,
      active: $("dep-active").checked,
    };
    try {
      const res = depId
        ? await apiFetch(`api/departures/${depId}`, { method: "PUT", body: JSON.stringify(payload) })
        : await apiFetch("api/departures", { method: "POST", body: JSON.stringify(payload) });
      closeDepForm();
      render(res.status);
    } catch (err) {
      alert(`Save failed: ${err.message}`);
    }
  });

  document.querySelectorAll(".quick-chips button[data-km]").forEach((btn) => {
    btn.addEventListener("click", () => { $("dep-distance").value = btn.dataset.km; });
  });
  document.querySelectorAll(".quick-chips button[data-hrs]").forEach((btn) => {
    btn.addEventListener("click", () => { $("dep-duration").value = btn.dataset.hrs; });
  });

  $("ctl-battery").addEventListener("change", (e) => pushOverride({ battery_enabled: e.target.checked }));
  $("ctl-ev").addEventListener("change", (e) => pushOverride({ ev_enabled: e.target.checked }));
  $("ctl-saldering").addEventListener("change", (e) => pushOverride({ saldering_active: e.target.checked }));
  $("ctl-dryrun").addEventListener("change", (e) => pushOverride({ dry_run: e.target.checked }));
  $("ctl-phase-mode").addEventListener("change", (e) => pushOverride({ phase_mode: e.target.value }));
  $("ctl-single-phase").addEventListener("change", (e) => pushOverride({ single_phase: e.target.value }));

  document.querySelectorAll(".zoom-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      scheduleZoom = btn.dataset.zoom || "current";
      document.querySelectorAll(".zoom-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderScheduleSection();
    });
  });

  loadStatus();
  setInterval(loadStatus, 30000);
});
