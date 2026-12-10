"use strict";

const byId = (id) => document.getElementById(id);
const statusLine = byId("status");
const form = byId("search");
const submit = byId("submit");
const filter = byId("filter");
const csv = byId("csv");
const json = byId("json");
const headers = [...document.querySelectorAll("th[data-key]")];
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let result = null;
let downloadUrl = null;
let sortKey = "distance_km";
let ascending = true;
let map, markers, circle, origin;

if (window.L) {
  map = L.map("map", { worldCopyJump: true, preferCanvas: true }).setView([25, 0], 2);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);
  markers = L.layerGroup().addTo(map);
} else {
  const fallback = byId("map");
  fallback.classList.add("map-fallback");
  fallback.textContent = "The map could not load. Search and downloads are still available.";
}

function websiteUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(/^[\w+.-]+:\/\//.test(value) ? value : `https://${value}`);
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

function displayLongitude(lon) {
  const offset = lon - result.center.lon;
  return lon - (offset > 180 ? 360 : offset < -180 ? -360 : 0);
}

function renderResults() {
  const all = result?.results ?? [];
  const term = filter.value.trim().toLocaleLowerCase();
  const shown = all.filter((row) => !term || ["name", "category", "address", "website", "phone", "email"]
    .some((key) => row[key].toLocaleLowerCase().includes(term)));
  shown.sort((a, b) => {
    const order = sortKey === "distance_km" ? a.distance_km - b.distance_km : collator.compare(a[sortKey], b[sortKey]);
    return ascending ? order : -order;
  });

  const rows = document.createDocumentFragment();
  markers?.clearLayers();
  for (const row of shown) {
    const tr = document.createElement("tr");
    const website = websiteUrl(row.website);
    const cells = [
      externalLink(row.name, row.osm_url), row.category, row.address,
      website ? externalLink(row.website, website) : row.website, row.phone, row.email,
      `${number.format(row.distance_km)} km`,
    ];
    for (const value of cells) {
      const td = tr.insertCell();
      if (value instanceof Node) td.append(value);
      else td.textContent = value || "—";
    }
    rows.append(tr);

    if (markers) {
      const popup = document.createElement("div");
      popup.append(externalLink(row.name, row.osm_url), document.createElement("br"), `${row.category} · ${number.format(row.distance_km)} km`);
      L.circleMarker([row.lat, displayLongitude(row.lon)], {
        radius: 5, color: "#245fb9", fillColor: "#317cff", weight: 1, fillOpacity: .8,
      }).bindPopup(popup).addTo(markers);
    }
  }
  byId("rows").replaceChildren(rows);
  byId("count").textContent = shown.length === all.length ? number.format(all.length) : `${number.format(shown.length)} / ${number.format(all.length)}`;
  byId("table-wrap").hidden = !shown.length;
  const empty = byId("empty");
  empty.hidden = !!shown.length;
  empty.textContent = !result ? "Search an area to see results here."
    : !all.length ? "No mapped manufacturing sites found. Try a different location or a larger radius."
    : "No results match your filter.";
  for (const th of headers) {
    if (th.dataset.key === sortKey) th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
    else th.removeAttribute("aria-sort");
  }
}

function renderArea() {
  const { center, radius_km: radius, source } = result;
  byId("map-label").textContent = `${center.label} · ${number.format(radius)} km radius`;
  byId("source").textContent = source;
  if (!map) return;
  circle?.remove();
  origin?.remove();
  const position = [center.lat, center.lon];
  circle = L.circle(position, {
    radius: radius * 1000, color: "#317cff", weight: 2, fillOpacity: .08, interactive: false,
  }).addTo(map);
  const label = document.createElement("span");
  label.textContent = center.label;
  origin = L.circleMarker(position, { radius: 6, color: "#172436", fillColor: "#fff", fillOpacity: 1 })
    .bindPopup(label).addTo(map);
  map.fitBounds(circle.getBounds(), { padding: [16, 16], maxZoom: 15 });
}

async function readResponse(response) {
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Check your location and radius and try again.");
  return data;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const location = byId("location").value.trim();
  if (!location) {
    statusLine.textContent = "Enter a place, address or lat, lon coordinates.";
    statusLine.dataset.error = "true";
    return;
  }
  submit.disabled = true;
  submit.textContent = "Searching…";
  statusLine.dataset.error = "false";
  statusLine.textContent = "Starting search. A new region may take several minutes to download and index.";
  try {
    const job = await readResponse(await fetch("/api/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ location, radius_km: byId("radius").valueAsNumber }),
    }));
    const jobUrl = `/api/search/${job.job_id}`;
    let status = await readResponse(await fetch(jobUrl, { cache: "no-store" }));
    while (status.stage !== "done") {
      statusLine.textContent = `${status.message}…`;
      await pause(1000);
      status = await readResponse(await fetch(jobUrl, { cache: "no-store" }));
    }
    const data = status.result;
    result = data;
    filter.value = "";
    filter.disabled = false;
    if (downloadUrl) URL.revokeObjectURL(downloadUrl);
    downloadUrl = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
    json.href = downloadUrl;
    csv.href = `${jobUrl}?format=csv`;
    json.hidden = csv.hidden = false;
    renderArea();
    renderResults();
    const count = data.results.length;
    statusLine.textContent = `Found ${number.format(count)} mapped ${count === 1 ? "site" : "sites"} within ${number.format(data.radius_km)} km.`;
  } catch (error) {
    statusLine.dataset.error = "true";
    statusLine.textContent = `${error.message}${result ? " The last successful search is still shown." : ""}`;
  } finally {
    submit.disabled = false;
    submit.textContent = "Search area";
  }
});

filter.addEventListener("input", renderResults);
for (const th of headers) {
  th.querySelector("button").addEventListener("click", () => {
    ascending = sortKey !== th.dataset.key || !ascending;
    sortKey = th.dataset.key;
    renderResults();
  });
}
