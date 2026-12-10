(() => {
  "use strict";

  const STORAGE_KEY = "ariya_web_prefs_v1";
  const OPENFREEMAP_STYLE = "https://tiles.openfreemap.org/styles/liberty";
  const RADIUS_SOURCE_ID = "search-radius";
  const DEFAULTS = window.ARIYA_DEFAULTS || {
    kwh: 63,
    duration_min: 60,
    radius_km: 20,
    min_kw: 100,
  };

  const form = document.getElementById("search-form");
  const kwhInput = document.getElementById("input-kwh");
  const durationInput = document.getElementById("input-duration");
  const radiusInput = document.getElementById("input-radius");
  const minKwSelect = document.getElementById("input-min-kw");
  const locateBtn = document.getElementById("btn-locate");
  const refreshBtn = document.getElementById("btn-refresh");
  const statusBar = document.getElementById("status-bar");
  const coordsLabel = document.getElementById("coords-label");
  const generatedAtEl = document.getElementById("generated-at");
  const bestContainer = document.getElementById("best-container");
  const listHeader = document.getElementById("list-header");
  const resultsCountEl = document.getElementById("results-count");
  const stationsList = document.getElementById("stations-list");
  const durationChips = Array.from(document.querySelectorAll(".chip[data-duration]"));

  let currentCoords = null; // { lat, lon, source }
  let map = null;
  let mapLoaded = false;
  let userMarker = null;
  let stationMarkers = [];
  let markerByKey = new Map();
  let activePopup = null;

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatEur(amount) {
    return (
      Number(amount).toLocaleString("fi-FI", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      }) + " €"
    );
  }

  function formatUnitEur(amount) {
    return (
      Number(amount).toLocaleString("fi-FI", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 3,
      }) + " €/kWh"
    );
  }

  function formatKm(km) {
    return (
      Number(km).toLocaleString("fi-FI", {
        minimumFractionDigits: 1,
        maximumFractionDigits: 1,
      }) + " km"
    );
  }

  function setStatus(message, level = "info") {
    statusBar.className = "status-bar";
    if (level === "error") {
      statusBar.classList.add("status-error");
    } else if (level === "warn") {
      statusBar.classList.add("status-warn");
    }
    statusBar.textContent = message;
  }

  function loadPrefs() {
    try {
      const raw = window.localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      const saved = JSON.parse(raw);
      if (saved.kwh) kwhInput.value = saved.kwh;
      if (saved.duration_min) durationInput.value = saved.duration_min;
      if (saved.radius_km) radiusInput.value = saved.radius_km;
      if (saved.min_kw !== undefined) minKwSelect.value = String(saved.min_kw);
    } catch (_err) {
      // Ignore storage errors (e.g. private browsing restrictions).
    }
    syncDurationChips();
  }

  function savePrefs() {
    const prefs = {
      kwh: Number(kwhInput.value) || DEFAULTS.kwh,
      duration_min: Number(durationInput.value) || DEFAULTS.duration_min,
      radius_km: Number(radiusInput.value) || DEFAULTS.radius_km,
      min_kw: Number(minKwSelect.value),
    };
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs));
    } catch (_err) {
      // Ignore storage write errors.
    }
    syncDurationChips();
    return prefs;
  }

  function syncDurationChips() {
    const val = String(durationInput.value);
    for (const chip of durationChips) {
      chip.classList.toggle("active", chip.dataset.duration === val);
    }
  }

  function createCircleGeoJson(lat, lon, radiusKm) {
    const steps = 64;
    const kmPerDegLat = 111.32;
    const kmPerDegLon = Math.max(1e-6, 111.32 * Math.cos((lat * Math.PI) / 180));
    const ring = [];
    for (let i = 0; i <= steps; i += 1) {
      const angle = (i / steps) * 2 * Math.PI;
      const dx = (radiusKm / kmPerDegLon) * Math.cos(angle);
      const dy = (radiusKm / kmPerDegLat) * Math.sin(angle);
      ring.push([lon + dx, lat + dy]);
    }
    return {
      type: "Feature",
      geometry: {
        type: "Polygon",
        coordinates: [ring],
      },
      properties: {},
    };
  }

  function updateRadiusCircle() {
    if (!map || !mapLoaded || !currentCoords) return;
    const radiusKm = Number(radiusInput.value) || DEFAULTS.radius_km;
    const data = createCircleGeoJson(currentCoords.lat, currentCoords.lon, radiusKm);
    const existing = map.getSource(RADIUS_SOURCE_ID);
    if (existing) {
      existing.setData(data);
      return;
    }

    map.addSource(RADIUS_SOURCE_ID, { type: "geojson", data });
    map.addLayer({
      id: "search-radius-fill",
      type: "fill",
      source: RADIUS_SOURCE_ID,
      paint: {
        "fill-color": "#0f62fe",
        "fill-opacity": 0.07,
      },
    });
    map.addLayer({
      id: "search-radius-outline",
      type: "line",
      source: RADIUS_SOURCE_ID,
      paint: {
        "line-color": "#0f62fe",
        "line-width": 1.5,
        "line-dasharray": [4, 4],
      },
    });
  }

  function initMap() {
    if (typeof window.maplibregl === "undefined") {
      setStatus("Karttakirjastoa (MapLibre) ei voitu ladata — hakutulokset näytetään listana.", "warn");
      return;
    }

    // Default view centered on Finland before geolocation is acquired.
    map = new maplibregl.Map({
      container: "map",
      style: OPENFREEMAP_STYLE,
      center: [25.7, 62.6],
      zoom: 5.5,
    });

    map.addControl(new maplibregl.NavigationControl(), "top-right");

    map.on("load", () => {
      mapLoaded = true;
      updateRadiusCircle();
    });

    map.on("click", (evt) => {
      // Ignore clicks originating from custom HTML station markers.
      if (evt.originalEvent && evt.originalEvent.target.closest(".price-marker")) {
        return;
      }
      setLocation(evt.lngLat.lat, evt.lngLat.lng, "kartalta valittu");
      runSearch();
    });
  }

  function setLocation(lat, lon, sourceLabel) {
    currentCoords = { lat, lon, source: sourceLabel };
    refreshBtn.disabled = false;
    coordsLabel.textContent = `Sijainti (${sourceLabel}): ${lat.toFixed(5)}, ${lon.toFixed(5)}`;

    if (!map) return;

    if (!userMarker) {
      const el = document.createElement("div");
      el.className = "user-location-marker";
      el.title = "Oma sijainti";
      userMarker = new maplibregl.Marker({ element: el })
        .setLngLat([lon, lat])
        .addTo(map);
    } else {
      userMarker.setLngLat([lon, lat]);
    }

    updateRadiusCircle();
  }

  function stationKey(station) {
    return `${station.country_code}:${station.party_id}:${station.location_id}`;
  }

  function navUrl(station) {
    return `https://www.google.com/maps/dir/?api=1&destination=${encodeURIComponent(
      `${station.latitude},${station.longitude}`
    )}`;
  }

  function buildAddress(station) {
    return [station.street, station.postal_code, station.city].filter(Boolean).join(", ");
  }

  function renderPricePills(station) {
    const parts = [];
    parts.push(`<span class="pill">Energia ${escapeHtml(formatEur(station.energy_incl_vat))}</span>`);
    if (station.time_incl_vat > 0) {
      parts.push(`<span class="pill pill-time">Aikamaksu ${escapeHtml(formatEur(station.time_incl_vat))}</span>`);
    }
    if (station.flat_incl_vat > 0) {
      parts.push(`<span class="pill">Aloitus ${escapeHtml(formatEur(station.flat_incl_vat))}</span>`);
    }
    return parts.join("");
  }

  function renderBestCard(station, query) {
    if (!station) {
      bestContainer.innerHTML = "";
      return;
    }
    const address = buildAddress(station);
    bestContainer.innerHTML = `
      <article class="best-card" data-key="${escapeHtml(stationKey(station))}">
        <span class="best-eyebrow">Halvin vapaa suurteholatausasema (${escapeHtml(query.kwh)} kWh / ${escapeHtml(query.duration_min)} min)</span>
        <div class="station-top">
          <div>
            <h2 class="station-title">${escapeHtml(station.name)}</h2>
            <p class="station-operator">${escapeHtml(station.operator_name)}</p>
          </div>
          <div class="price-block">
            <div class="price-main">${escapeHtml(formatEur(station.total_incl_vat))}</div>
            <div class="price-sub">${escapeHtml(formatUnitEur(station.effective_eur_per_kwh))} (sis. ALV)</div>
            <div class="price-sub">alv 0 %: ${escapeHtml(formatEur(station.total_excl_vat))}</div>
          </div>
        </div>
        ${address ? `<div class="station-address">${escapeHtml(address)}</div>` : ""}
        <div class="station-meta">
          <span class="pill pill-green">${escapeHtml(station.available_evses)} vapaa</span>
          <span class="pill">${escapeHtml(Math.round(station.max_power_kw))} kW</span>
          <span class="pill">${escapeHtml(formatKm(station.distance_km))}</span>
          ${renderPricePills(station)}
        </div>
        <div class="card-footer">
          <button type="button" class="btn btn-secondary btn-focus-best">Näytä kartalla</button>
          <a class="nav-link" href="${navUrl(station)}" target="_blank" rel="noopener noreferrer">
            Navigoi (Google Maps) ↗
          </a>
        </div>
      </article>
    `;

    const focusBtn = bestContainer.querySelector(".btn-focus-best");
    if (focusBtn) {
      focusBtn.addEventListener("click", () => focusStationOnMap(station));
    }
  }

  function renderStationsList(stations) {
    if (!stations.length) {
      listHeader.hidden = true;
      stationsList.innerHTML = `
        <div class="empty-state">
          Valitulla säteellä ei löytynyt vapaita suurteholatausasemia, joille on laskettava tariffi.
          Kokeile kasvattaa hakusädettä tai laskea minimitehoa.
        </div>
      `;
      return;
    }

    listHeader.hidden = false;
    resultsCountEl.textContent = `${stations.length} asemaa`;

    stationsList.innerHTML = stations
      .map((station, idx) => {
        const key = stationKey(station);
        const address = buildAddress(station);
        return `
          <article class="station-card" data-key="${escapeHtml(key)}">
            <div class="station-top">
              <div>
                <h3 class="station-title">${idx + 1}. ${escapeHtml(station.name)}</h3>
                <p class="station-operator">${escapeHtml(station.operator_name)}</p>
              </div>
              <div class="price-block">
                <div class="price-main">${escapeHtml(formatEur(station.total_incl_vat))}</div>
                <div class="price-sub">${escapeHtml(formatUnitEur(station.effective_eur_per_kwh))}</div>
              </div>
            </div>
            ${address ? `<div class="station-address">${escapeHtml(address)}</div>` : ""}
            <div class="station-meta">
              <span class="pill pill-green">${escapeHtml(station.available_evses)} vapaa</span>
              <span class="pill">${escapeHtml(Math.round(station.max_power_kw))} kW</span>
              <span class="pill">${escapeHtml(formatKm(station.distance_km))}</span>
              ${renderPricePills(station)}
            </div>
            <div class="card-footer">
              <span class="price-sub">Tariffi: ${escapeHtml(station.tariff_type || "STANDARD")}</span>
              <a class="nav-link" href="${navUrl(station)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">
                Navigoi ↗
              </a>
            </div>
          </article>
        `;
      })
      .join("");

    const cards = stationsList.querySelectorAll(".station-card");
    cards.forEach((card, idx) => {
      card.addEventListener("click", () => {
        cards.forEach((c) => c.classList.remove("selected"));
        card.classList.add("selected");
        focusStationOnMap(stations[idx]);
      });
    });
  }

  function buildPopupHtml(station) {
    const address = buildAddress(station);
    return `
      <div class="popup-content">
        <strong>${escapeHtml(station.name)}</strong>
        <div>${escapeHtml(station.operator_name)}${address ? " · " + escapeHtml(address) : ""}</div>
        <div style="margin-top:4px;">
          <b>${escapeHtml(formatEur(station.total_incl_vat))}</b>
          (${escapeHtml(formatUnitEur(station.effective_eur_per_kwh))}, sis. ALV)
        </div>
        <div>${escapeHtml(station.available_evses)} vapaa · ${escapeHtml(Math.round(station.max_power_kw))} kW · ${escapeHtml(formatKm(station.distance_km))}</div>
        <div style="margin-top:6px;">
          <a href="${navUrl(station)}" target="_blank" rel="noopener noreferrer">Navigoi (Google Maps) ↗</a>
        </div>
      </div>
    `;
  }

  function openStationPopup(station) {
    if (!map) return;
    if (activePopup) {
      activePopup.remove();
      activePopup = null;
    }
    activePopup = new maplibregl.Popup({ offset: 18 })
      .setLngLat([station.longitude, station.latitude])
      .setHTML(buildPopupHtml(station))
      .addTo(map);
  }

  function renderMapMarkers(stations) {
    if (!map) return;
    if (activePopup) {
      activePopup.remove();
      activePopup = null;
    }
    stationMarkers.forEach((marker) => marker.remove());
    stationMarkers = [];
    markerByKey.clear();

    const bounds = new maplibregl.LngLatBounds();
    let hasBounds = false;
    if (currentCoords) {
      bounds.extend([currentCoords.lon, currentCoords.lat]);
      hasBounds = true;
    }

    // Add cheapest marker last so it stays visually on top of overlapping markers.
    const indexed = stations.map((station, idx) => ({ station, isBest: idx === 0 })).reverse();

    indexed.forEach(({ station, isBest }) => {
      const el = document.createElement("div");
      el.className = `price-marker ${isBest ? "is-best" : ""}`;
      el.textContent = formatEur(station.total_incl_vat);
      el.addEventListener("click", (evt) => {
        evt.stopPropagation();
        openStationPopup(station);
      });

      const marker = new maplibregl.Marker({ element: el })
        .setLngLat([station.longitude, station.latitude])
        .addTo(map);

      stationMarkers.push(marker);
      markerByKey.set(stationKey(station), { marker, station });
      bounds.extend([station.longitude, station.latitude]);
      hasBounds = true;
    });

    if (stations.length > 0 && hasBounds) {
      map.fitBounds(bounds, { padding: 48, maxZoom: 13 });
      openStationPopup(stations[0]);
    } else if (currentCoords) {
      map.flyTo({ center: [currentCoords.lon, currentCoords.lat], zoom: 11 });
    }
  }

  function focusStationOnMap(station) {
    if (!map) return;
    map.flyTo({
      center: [station.longitude, station.latitude],
      zoom: Math.max(map.getZoom(), 13),
    });
    openStationPopup(station);
  }

  async function runSearch() {
    const prefs = savePrefs();
    if (!currentCoords) {
      setStatus("Valitse ensin sijainti (paina 'Hae sijaintini ja etsi' tai klikkaa karttaa).", "warn");
      return;
    }

    setLocation(currentCoords.lat, currentCoords.lon, currentCoords.source || "valittu");
    setStatus("Haetaan vapaita suurteholatausasemia ja lasketaan hintoja...");
    locateBtn.disabled = true;
    refreshBtn.disabled = true;

    const params = new URLSearchParams({
      lat: currentCoords.lat.toFixed(6),
      lon: currentCoords.lon.toFixed(6),
      kwh: String(prefs.kwh),
      duration_min: String(prefs.duration_min),
      radius_km: String(prefs.radius_km),
      min_kw: String(prefs.min_kw),
    });

    try {
      const response = await fetch(`/api/chargers?${params.toString()}`, {
        headers: { Accept: "application/json" },
      });
      const payload = await response.json();
      if (!response.ok) {
        throw new Error(payload.error || `Palvelin palautti virheen (${response.status})`);
      }

      const generated = new Date(payload.generated_at);
      generatedAtEl.textContent = `Päivitetty ${generated.toLocaleTimeString("fi-FI", {
        hour: "2-digit",
        minute: "2-digit",
      })}`;

      renderBestCard(payload.best, payload.query);
      renderStationsList(payload.stations || []);
      renderMapMarkers(payload.stations || []);

      if (payload.count > 0) {
        setStatus(
          `Löytyi ${payload.count} vapaata asemaa ${prefs.radius_km} km säteellä. Halvin: ${payload.best.name} (${formatEur(payload.best.total_incl_vat)}).`
        );
      } else {
        setStatus(
          `Ei vapaita ≥ ${prefs.min_kw} kW CCS-asemia ${prefs.radius_km} km säteellä.`,
          "warn"
        );
      }
    } catch (err) {
      setStatus(`Haku epäonnistui: ${err.message}`, "error");
    } finally {
      locateBtn.disabled = false;
      refreshBtn.disabled = !currentCoords;
    }
  }

  function requestBrowserLocation() {
    savePrefs();
    if (!("geolocation" in navigator)) {
      setStatus("Selain ei tue paikannusta. Klikkaa sijaintia suoraan kartalta.", "warn");
      return;
    }

    setStatus("Haetaan selaimen sijaintia...");
    locateBtn.disabled = true;

    navigator.geolocation.getCurrentPosition(
      (position) => {
        locateBtn.disabled = false;
        setLocation(position.coords.latitude, position.coords.longitude, "selain");
        runSearch();
      },
      (err) => {
        locateBtn.disabled = false;
        let msg = "Sijainnin haku epäonnistui.";
        if (err.code === err.PERMISSION_DENIED) {
          msg = "Sijainnin lupa evättiin. Voit sallia sijainnin tai klikata hakupisteen suoraan kartalta.";
        } else if (err.code === err.POSITION_UNAVAILABLE) {
          msg = "Sijaintitietoa ei ole saatavilla. Klikkaa hakupiste kartalta.";
        } else if (err.code === err.TIMEOUT) {
          msg = "Sijainnin haku aikakatkaistiin. Yritä uudelleen tai klikkaa karttaa.";
        }
        if (
          window.location.protocol !== "https:" &&
          window.location.hostname !== "localhost" &&
          window.location.hostname !== "127.0.0.1"
        ) {
          msg += " (Huom: selaimet vaativat HTTPS-yhteyden paikannukselle.)";
        }
        setStatus(msg, "warn");
      },
      {
        enableHighAccuracy: true,
        timeout: 12000,
        maximumAge: 60000,
      }
    );
  }

  durationChips.forEach((chip) => {
    chip.addEventListener("click", () => {
      durationInput.value = chip.dataset.duration;
      savePrefs();
      if (currentCoords) runSearch();
    });
  });

  [kwhInput, durationInput, radiusInput, minKwSelect].forEach((el) => {
    el.addEventListener("change", () => {
      savePrefs();
      updateRadiusCircle();
    });
  });

  locateBtn.addEventListener("click", requestBrowserLocation);
  form.addEventListener("submit", (evt) => {
    evt.preventDefault();
    runSearch();
  });

  loadPrefs();
  initMap();
})();
