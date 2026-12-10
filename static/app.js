"use strict";

const $ = (id) => document.getElementById(id);
const filter = $("filter"), category = $("category"), scope = $("include-other"), statusLine = $("status");
const progress = $("search-progress"), matches = $("matches"), picker = $("place-picker");
const cancelButton = $("cancel-search");
const headers = [...document.querySelectorAll("th[data-key]")];
const nf = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
const contact = ["website", "phone", "email"];
const searchable = ["name", "category", "address", ...contact];
const pageSize = 25;
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let result, jobUrl, activeJobUrl, locationWithMatches, selected;
let shown = [], page = 0, sort = "distance_km", ascending = true, busy = false;
let map, markers, icon, circle, origin;
const markerBySite = new Map();

if (window.L) {
  map = L.map("map", { worldCopyJump: true }).setView([25, 0], 2);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);
  markers = (L.markerClusterGroup ? L.markerClusterGroup({ showCoverageOnHover: false }) : L.layerGroup()).addTo(map);
  icon = L.divIcon({ className: "site-marker", iconSize: [12, 12] });
} else {
  $("map").classList.add("map-fallback");
  $("map").textContent = "The map could not load. Search and downloads are still available.";
}

function websiteUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(/^[\w+.-]+:\/\//.test(value) ? value : "https://" + value);
    return ["http:", "https:"].includes(url.protocol) && !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

function externalLink(text, href) {
  const a = document.createElement("a");
  a.textContent = text;
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

function updateCategories() {
  const chosen = category.value;
  const options = [...new Set(scopedRows().map((row) => row.category))].sort(collator.compare);
  category.replaceChildren(new Option("All categories", ""), ...options.map((option) => new Option(option, option)));
  category.value = options.includes(chosen) ? chosen : "";
}

function scopedRows() {
  return scope.checked ? result.results : result.results.filter((row) => row.kind === "factory");
}

function sortRows() {
  shown.sort((a, b) => {
    if (contact.includes(sort) && !!a[sort] !== !!b[sort]) return a[sort] ? -1 : 1;
    const order = sort === "distance_km" ? a[sort] - b[sort] : collator.compare(a[sort], b[sort]);
    return ascending ? order : -order;
  });
  page = 0;
  renderPage();
}

function renderPage() {
  const rows = document.createDocumentFragment(), start = page * pageSize;
  for (const row of shown.slice(start, start + pageSize)) {
    const tr = document.createElement("tr");
    const name = document.createElement("button");
    name.type = "button";
    name.className = "row-link";
    name.textContent = row.name;
    markSelected(tr, name, row);
    tr.addEventListener("click", (event) => {
      if (!event.target.closest("a")) focusMarker(row);
    });
    const website = websiteUrl(row.website);
    for (const value of [map ? name : externalLink(row.name, row.osm_url), row.category, row.address,
      website ? externalLink(row.website, website) : row.website, row.phone, row.email, nf.format(row.distance_km) + " km"]) {
      const td = tr.insertCell();
      if (value instanceof Node) td.append(value);
      else td.textContent = value || "—";
    }
    rows.append(tr);
  }
  $("rows").replaceChildren(rows);
  $("table-wrap").scrollTop = 0;
  $("pagination").hidden = !shown.length;
  $("previous").disabled = page === 0;
  $("next").disabled = start + pageSize >= shown.length;
  $("page-status").textContent = shown.length
    ? nf.format(start + 1) + "–" + nf.format(Math.min(start + pageSize, shown.length)) + " of " + nf.format(shown.length) : "";
  for (const th of headers) {
    if (th.dataset.key === sort) th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
    else th.removeAttribute("aria-sort");
  }
}

function markSelected(tr, name, row) {
  tr.dataset.selected = String(row.osm_url === selected);
  name.setAttribute("aria-pressed", tr.dataset.selected);
}

function focusRow(row) {
  const index = shown.indexOf(row);
  if (index < 0) return;
  selected = row.osm_url;
  page = Math.floor(index / pageSize);
  renderPage();
  $("rows").rows[index % pageSize].scrollIntoView({ block: "nearest", inline: "nearest" });
}

function focusMarker(row) {
  const marker = markerBySite.get(row.osm_url);
  if (!marker) return;
  selected = row.osm_url;
  for (const tr of $("rows").rows) {
    markSelected(tr, tr.querySelector(".row-link"), shown[page * pageSize + tr.sectionRowIndex]);
  }
  const open = () => {
    if (selected !== row.osm_url || markerBySite.get(selected) !== marker) return;
    marker.openPopup();
    $("map").scrollIntoView({ block: "nearest" });
  };
  if (markers.zoomToShowLayer) markers.zoomToShowLayer(marker, open);
  else {
    map.panTo(marker.getLatLng());
    open();
  }
}

function renderMarkers() {
  if (!markers) return;
  markers.clearLayers();
  markerBySite.clear();
  const layers = shown.map((row) => {
    const offset = row.lon - result.center.lon;
    const lon = row.lon - (offset > 180 ? 360 : offset < -180 ? -360 : 0);
    const marker = L.marker([row.lat, lon], { icon, title: row.name, alt: row.name });
    marker.bindPopup(() => {
      const popup = document.createElement("div");
      popup.append(externalLink(row.name, row.osm_url), document.createElement("br"),
        row.category + " · " + nf.format(row.distance_km) + " km");
      return popup;
    });
    marker.on("click", () => focusRow(row));
    markerBySite.set(row.osm_url, marker);
    return marker;
  });
  if (markers.addLayers) markers.addLayers(layers);
  else for (const layer of layers) markers.addLayer(layer);
}

function applyFilters() {
  if (!result) return;
  const base = scopedRows(), term = filter.value.trim().toLocaleLowerCase();
  shown = base.filter((row) => (!category.value || category.value === row.category) && (!term || row.searchText.includes(term)));
  if (!shown.some((row) => row.osm_url === selected)) selected = null;
  const count = nf.format(shown.length);
  $("count").textContent = shown.length === base.length ? count : count + " / " + nf.format(base.length);
  for (const format of ["csv", "json"]) {
    const filtered = term || category.value || base.length !== result.results.length;
    $(format).textContent = "Export " + format.toUpperCase() + (filtered ? " (" + count + ")" : "");
  }
  $("table-wrap").hidden = !shown.length;
  $("empty").hidden = !!shown.length;
  $("empty").textContent = base.length ? "No results match your filters."
    : "No manufacturing sites in this scope. Try including workshops and industrial zones or expanding the radius.";
  const excluded = result.results.length - base.length;
  $("scope-detail").textContent = excluded ? nf.format(excluded) + " workshops and industrial sites hidden" : "";
  sortRows();
  renderMarkers();
}

function renderArea() {
  const { center, radius_km: radius, source } = result;
  $("map-label").textContent = center.label + " · " + nf.format(radius) + " km radius";
  $("source").textContent = source;
  if (!map) return;
  circle?.remove();
  origin?.remove();
  circle = L.circle([center.lat, center.lon], {
    radius: radius * 1000, color: "#317cff", weight: 2, fillOpacity: .08, interactive: false,
  }).addTo(map);
  const label = document.createElement("span");
  label.textContent = center.label;
  origin = L.circleMarker([center.lat, center.lon], { radius: 6, color: "#172436", fillColor: "#fff", fillOpacity: 1 })
    .bindPopup(label).addTo(map);
  map.fitBounds(circle.getBounds(), { padding: [16, 16], maxZoom: 15 });
}

async function readResponse(response) {
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Check your location and radius and try again.");
  return data;
}

function setBusy(active) {
  busy = active;
  for (const id of ["submit", "location", "radius", "matches", "use-match"]) $(id).disabled = active;
  $("submit").textContent = active ? "Searching…" : "Search area";
  $("search-progress-controls").hidden = !active;
  progress.removeAttribute("value");
}

function reportError(error) {
  statusLine.dataset.error = "true";
  statusLine.textContent = error.message + (result ? " The last successful search is still shown." : "");
}

async function pollJob(url) {
  let failures = 0;
  for (;;) {
    let state;
    try {
      const response = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(15000) });
      if ([502, 503, 504].includes(response.status) && !response.headers.get("Content-Type")?.includes("application/json")) {
        throw new TypeError("Gateway unavailable");
      }
      state = await readResponse(response);
    } catch (error) {
      if (!(error instanceof TypeError) && error.name !== "TimeoutError") throw error;
      if (++failures > 8) throw new Error("Could not reconnect to the search. The background job may still be running.");
      statusLine.textContent = "Connection interrupted. Retrying the same search…";
      await pause(Math.min(15000, 1000 * 2 ** (failures - 1)));
      continue;
    }
    failures = 0;
    if (state.stage === "done" || state.stage === "cancelled") return state;
    if (state.stage === "cancelling") cancelButton.disabled = true;
    statusLine.textContent = state.message;
    const size = /^Downloading .+: ([\d,]+) MB \/ ([\d,]+) MB$/.exec(state.message);
    if (size) {
      progress.max = Number(size[2].replaceAll(",", "")) || 1;
      progress.value = Number(size[1].replaceAll(",", ""));
    } else {
      progress.removeAttribute("value");
    }
    await pause(1000);
  }
}

async function submitSearch() {
  if (busy) return;
  const location = $("location").value.trim();
  if (!location) {
    reportError(new Error("Enter a place, address or lat, lon coordinates."));
    return;
  }
  setBusy(true);
  statusLine.dataset.error = "false";
  let showPicker = false;
  try {
    if (locationWithMatches !== location) {
      statusLine.textContent = "Looking up location matches…";
      const { candidates } = await readResponse(await fetch("/api/locations?" + new URLSearchParams({ location })));
      if (candidates.length > 1) {
        locationWithMatches = location;
        matches.replaceChildren(...candidates.map((place, index) => new Option(place.label, index)));
        picker.hidden = false;
        showPicker = true;
        statusLine.textContent = "Multiple locations matched. Choose the one to search.";
        return;
      }
    }
    statusLine.textContent = "Starting search. A new region may take several minutes to prepare.";
    const job = await readResponse(await fetch("/api/search", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ location, radius_km: $("radius").valueAsNumber,
        candidate: locationWithMatches === location ? Number(matches.value) : 0 }),
    }));
    const url = "/api/search/" + job.job_id;
    activeJobUrl = url;
    cancelButton.hidden = false;
    cancelButton.disabled = false;
    const state = await pollJob(url);
    if (state.stage === "cancelled") {
      statusLine.textContent = state.message;
      return;
    }
    result = state.result;
    jobUrl = url;
    selected = null;
    for (const row of result.results) row.searchText = searchable.map((key) => row[key].toLocaleLowerCase()).join("\n");
    filter.value = "";
    category.value = "";
    filter.disabled = category.disabled = false;
    $("csv").hidden = $("json").hidden = false;
    updateCategories();
    renderArea();
    applyFilters();
    statusLine.textContent = "Search complete · " + nf.format(result.radius_km) + " km around " + result.center.label;
  } catch (error) {
    reportError(error);
  } finally {
    activeJobUrl = null;
    cancelButton.hidden = true;
    setBusy(false);
    if (showPicker) matches.focus();
  }
}

async function cancelSearch() {
  if (!activeJobUrl || cancelButton.disabled) return;
  const url = activeJobUrl;
  cancelButton.disabled = true;
  try {
    await readResponse(await fetch(url, { method: "DELETE", signal: AbortSignal.timeout(15000) }));
  } catch {
    if (url === activeJobUrl) {
      cancelButton.disabled = false;
      statusLine.textContent = "Could not request cancellation. Try Cancel again.";
    }
  }
}

async function download(format) {
  $(format).disabled = true;
  try {
    const response = await fetch(jobUrl + "/export?format=" + format, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sites: shown.map((row) => row.osm_url) }),
    });
    if (!response.ok) await readResponse(response);
    const link = document.createElement("a");
    link.href = URL.createObjectURL(await response.blob());
    link.download = "manufacturing-results." + format;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  } catch (error) {
    reportError(error);
  } finally {
    $(format).disabled = false;
  }
}

$("search").addEventListener("submit", (event) => {
  event.preventDefault();
  submitSearch();
});
$("use-match").addEventListener("click", () => $("search").requestSubmit());
cancelButton.addEventListener("click", cancelSearch);
$("location").addEventListener("input", () => { picker.hidden = true; locationWithMatches = null; });
for (const format of ["csv", "json"]) $(format).addEventListener("click", () => download(format));
scope.addEventListener("change", () => {
  if (result) updateCategories();
  applyFilters();
});
filter.addEventListener("input", applyFilters);
category.addEventListener("change", applyFilters);
$("previous").addEventListener("click", () => { page -= 1; renderPage(); });
$("next").addEventListener("click", () => { page += 1; renderPage(); });
for (const th of headers) {
  th.querySelector("button").addEventListener("click", () => {
    ascending = sort !== th.dataset.key || !ascending;
    sort = th.dataset.key;
    sortRows();
  });
}
