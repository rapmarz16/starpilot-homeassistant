/* Drop-in StarPilot summary Lovelace card (custom:starpilot-card). */
(() => {
  const KEYS = [
    "online",
    "driving",
    "arriving",
    "needs_attention",
    "low_voltage_backoff",
    "update_available",
    "vehicle_state",
    "active_connection",
    "eta_home",
    "battery_voltage",
    "week_engaged_percent",
    "sentry_event_count",
    "last_drive_distance",
    "last_drive_duration",
    "last_drive_engaged_percent",
    "last_drive_aol_percent",
    "refresh",
    "capture_wide_snapshot",
  ];

  const CONN_LABELS = {
    zerog: "ZeroG Push",
    firestar_link: "Firestar Link",
    local_lan: "Local LAN",
    tailscale: "Tailscale",
  };

  const ALERT_LABELS = {
    overheating: "Device overheating",
    low_battery: "Low 12V battery",
    low_storage: "Low storage space",
  };

  const VALID = (st) =>
    st && st.state !== undefined && st.state !== "unknown" && st.state !== "unavailable";

  class StarPilotCard extends HTMLElement {
    setConfig(config) {
      this._config = config || {};
      this._lastSig = null;
    }

    getCardSize() {
      return 4;
    }

    getGridOptions() {
      return { columns: 12, min_columns: 6, rows: 4, min_rows: 3 };
    }

    static getStubConfig() {
      return {};
    }

    set hass(hass) {
      this._hass = hass;
      const cars = {};
      for (const entry of Object.values(hass.entities || {})) {
        if (entry.platform === "starpilot" && KEYS.includes(entry.translation_key)) {
          (cars[entry.device_id] ??= {})[entry.translation_key] = entry.entity_id;
        }
      }

      const deviceId = this._config?.device_id || Object.keys(cars)[0];
      const ids = (deviceId && cars[deviceId]) || {};
      const states = Object.fromEntries(
        Object.entries(ids).map(([key, id]) => [key, hass.states?.[id]])
      );

      const sig = JSON.stringify([
        deviceId || "",
        Object.values(states).map((s) => [s?.state, s?.last_updated]),
      ]);
      if (sig === this._lastSig) return;
      this._lastSig = sig;
      this._deviceId = deviceId;
      this._ids = ids;
      this._render(states, ids, deviceId ? hass.devices?.[deviceId] : null);
    }

    _el(tag, cls, text) {
      const el = document.createElement(tag);
      if (cls) el.className = cls;
      if (text !== undefined && text !== null) el.textContent = String(text);
      return el;
    }

    _moreInfo(entityId) {
      if (!entityId) return;
      this.dispatchEvent(
        new CustomEvent("hass-more-info", {
          detail: { entityId },
          bubbles: true,
          composed: true,
        })
      );
    }

    _headline(states) {
      const eta = Number.parseInt(states.eta_home?.state, 10);
      if (states.arriving?.state === "on") {
        return Number.isFinite(eta) ? `Home in ${Math.max(1, eta)} min` : "Almost home";
      }
      const vs = states.vehicle_state?.state;
      if (vs === "driving") return Number.isFinite(eta) ? `Home in ${Math.max(1, eta)} min` : "Driving";
      if (vs === "parked") return "Parked";
      if (vs === "standby") return "Standby";
      if (vs === "offline" || states.online?.state === "off") return "Offline";
      return "StarPilot";
    }

    _pillInfo(states) {
      const vs = states.vehicle_state?.state;
      if (states.arriving?.state === "on") return { label: "Arriving", cls: "pill-live" };
      if (vs === "driving") return { label: "Driving", cls: "pill-live" };
      if (vs === "parked") return { label: "Parked", cls: "pill-parked" };
      if (vs === "standby") return { label: "Standby", cls: "pill-parked" };
      return { label: "Offline", cls: "pill-off" };
    }

    _formatDistance(states) {
      const st = states.last_drive_distance;
      if (!VALID(st)) return null;
      const raw = Number.parseFloat(st.state);
      if (!Number.isFinite(raw)) return null;
      const unit = st.attributes?.unit_of_measurement || "km";
      return `${raw.toFixed(1)} ${unit}`;
    }

    _formatLastDrive(states) {
      const parts = [];
      const dist = this._formatDistance(states);
      if (dist) parts.push(dist);
      if (VALID(states.last_drive_duration)) {
        const mins = Number.parseFloat(states.last_drive_duration.state);
        if (Number.isFinite(mins)) parts.push(`${Math.round(mins)} min`);
      }
      if (VALID(states.last_drive_engaged_percent)) {
        const eng = Number.parseFloat(states.last_drive_engaged_percent.state);
        if (Number.isFinite(eng)) parts.push(`${Math.round(eng)}% engaged`);
      }
      if (VALID(states.last_drive_aol_percent)) {
        const aol = Number.parseFloat(states.last_drive_aol_percent.state);
        if (Number.isFinite(aol)) parts.push(`${Math.round(aol)}% AOL`);
      }
      return parts.join(" · ");
    }

    _render(states, ids, device) {
      if (!this.shadowRoot) this.attachShadow({ mode: "open" });

      const style = this._el(
        "style",
        "",
        `
        ha-card {
          padding: 16px;
          background:
            radial-gradient(circle at 8% 0%, rgba(157, 114, 255, 0.14), transparent 55%),
            radial-gradient(circle at 96% 10%, rgba(77, 232, 232, 0.10), transparent 50%),
            var(--ha-card-background, var(--card-background-color, #161228));
          display: flex;
          flex-direction: column;
          gap: 12px;
        }
        .head {
          display: flex;
          align-items: flex-start;
          justify-content: space-between;
          gap: 10px;
        }
        .brand {
          display: flex;
          align-items: center;
          gap: 10px;
          min-width: 0;
        }
        .badge {
          width: 36px;
          height: 36px;
          border-radius: 10px;
          background: rgba(157, 114, 255, 0.18);
          border: 1px solid rgba(157, 114, 255, 0.35);
          display: grid;
          place-items: center;
          color: var(--primary-color, #9d72ff);
          flex: none;
        }
        .sub {
          font-size: 12px;
          color: var(--secondary-text-color);
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .headline {
          font-size: 18px;
          font-weight: 600;
          color: var(--primary-text-color);
          line-height: 1.25;
        }
        .pill {
          font-size: 11px;
          font-weight: 600;
          padding: 3px 10px;
          border-radius: 999px;
          display: inline-flex;
          align-items: center;
          gap: 5px;
          white-space: nowrap;
          flex: none;
        }
        .dot {
          width: 6px;
          height: 6px;
          border-radius: 50%;
          background: currentColor;
        }
        .pill-live {
          color: var(--success-color, #5ce8d9);
          background: rgba(92, 232, 217, 0.14);
          border: 1px solid rgba(92, 232, 217, 0.35);
        }
        .pill-parked {
          color: var(--primary-color, #9d72ff);
          background: rgba(157, 114, 255, 0.14);
          border: 1px solid rgba(157, 114, 255, 0.35);
        }
        .pill-off {
          color: var(--secondary-text-color);
          background: rgba(160, 160, 180, 0.12);
          border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.12));
        }
        .alert {
          display: flex;
          align-items: center;
          gap: 8px;
          padding: 8px 10px;
          border-radius: 10px;
          border: 1px solid rgba(255, 87, 123, 0.4);
          background: rgba(255, 87, 123, 0.12);
          color: var(--error-color, #ff577b);
          font-size: 12px;
          font-weight: 500;
          cursor: pointer;
          text-align: start;
          width: 100%;
          font-family: inherit;
        }
        .metrics {
          display: grid;
          grid-template-columns: repeat(3, minmax(0, 1fr));
          gap: 8px;
        }
        .metric {
          background: rgba(255, 255, 255, 0.04);
          border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.1));
          border-radius: 10px;
          padding: 8px 10px;
          cursor: pointer;
          text-align: start;
          color: inherit;
          font-family: inherit;
        }
        .metric-k {
          font-size: 11px;
          color: var(--secondary-text-color);
        }
        .metric-v {
          font-size: 15px;
          font-weight: 600;
          color: var(--primary-text-color);
          margin-top: 1px;
        }
        .metric-s {
          font-size: 10.5px;
          color: var(--secondary-text-color);
        }
        .drive {
          display: flex;
          flex-direction: column;
          gap: 2px;
          padding: 9px 11px;
          border-radius: 10px;
          background: rgba(255, 255, 255, 0.04);
          border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.1));
          cursor: pointer;
          text-align: start;
          color: inherit;
          font-family: inherit;
          width: 100%;
        }
        .drive-t {
          font-size: 12px;
          font-weight: 600;
          color: var(--primary-text-color);
        }
        .drive-s {
          font-size: 11.5px;
          color: var(--secondary-text-color);
        }
        .actions {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
        }
        .chips {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
        }
        .chip {
          font-size: 11.5px;
          font-weight: 500;
          padding: 5px 10px;
          border-radius: 8px;
          background: rgba(255, 255, 255, 0.06);
          border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.12));
          color: var(--primary-text-color);
          cursor: pointer;
          font-family: inherit;
        }
        .chip:hover {
          border-color: var(--primary-color, #9d72ff);
        }
        .dash-link {
          background: none;
          border: 0;
          padding: 4px 2px;
          color: var(--primary-color, #9d72ff);
          font-size: 12px;
          font-weight: 600;
          cursor: pointer;
          font-family: inherit;
          white-space: nowrap;
        }
      `
      );

      const card = document.createElement("ha-card");

      if (!Object.keys(ids).length) {
        card.append(
          this._el("div", "headline", "StarPilot"),
          this._el("div", "sub", "Add the StarPilot integration to display your vehicle here.")
        );
        this.shadowRoot.replaceChildren(style, card);
        return;
      }

      // Header
      const head = this._el("div", "head");
      const brand = this._el("div", "brand");
      const badge = this._el("div", "badge");
      const logo = document.createElement("ha-icon");
      logo.setAttribute("icon", "starpilot:logo");
      badge.append(logo);

      const titles = this._el("div");
      const carName = device?.name_by_user || device?.name || "StarPilot";
      const connRaw = states.active_connection?.state;
      const connLabel = CONN_LABELS[connRaw] || "";
      titles.append(
        this._el("div", "sub", connLabel ? `${carName} · ${connLabel}` : carName),
        this._el("div", "headline", this._headline(states))
      );
      brand.append(badge, titles);

      const pillInfo = this._pillInfo(states);
      const pill = this._el("span", `pill ${pillInfo.cls}`);
      pill.append(this._el("span", "dot"), document.createTextNode(pillInfo.label));
      head.append(brand, pill);
      card.append(head);

      // Alert banner (if sustained health alert active)
      const activeAlerts = states.needs_attention?.attributes?.alerts || [];
      if (states.needs_attention?.state === "on" && activeAlerts.length) {
        const alertBtn = this._el("button", "alert");
        alertBtn.type = "button";
        const warnIcon = document.createElement("ha-icon");
        warnIcon.setAttribute("icon", "mdi:alert-circle-outline");
        const labels = activeAlerts.map((a) => ALERT_LABELS[a] || a).join(" · ");
        alertBtn.append(warnIcon, document.createTextNode(labels));
        alertBtn.addEventListener("click", () => this._moreInfo(ids.needs_attention));
        card.append(alertBtn);
      }

      // 3-column metrics
      const metrics = this._el("div", "metrics");

      const battVal = VALID(states.battery_voltage)
        ? `${Number.parseFloat(states.battery_voltage.state).toFixed(1)} V`
        : "—";
      const battSub = states.low_voltage_backoff?.state === "on" ? "Low 12V" : "Healthy";
      metrics.append(this._metricTile("12V Battery", battVal, battSub, ids.battery_voltage));

      const engVal = VALID(states.week_engaged_percent)
        ? `${Math.round(Number.parseFloat(states.week_engaged_percent.state))}%`
        : "—";
      metrics.append(this._metricTile("Engagement", engVal, "This week", ids.week_engaged_percent));

      const updReady = states.update_available?.state === "on";
      const sentryCount = VALID(states.sentry_event_count)
        ? Number.parseInt(states.sentry_event_count.state, 10)
        : 0;
      const statusVal = updReady ? "Update" : sentryCount > 0 ? `${sentryCount} new` : "Clear";
      const statusSub = updReady ? "Available" : sentryCount > 0 ? "Sentry events" : "Up to date";
      metrics.append(
        this._metricTile(
          "Sentry / OTA",
          statusVal,
          statusSub,
          updReady ? ids.update_available : ids.sentry_event_count
        )
      );
      card.append(metrics);

      // Last drive bar
      const driveSummary = this._formatLastDrive(states);
      if (driveSummary) {
        const driveBtn = this._el("button", "drive");
        driveBtn.type = "button";
        driveBtn.append(
          this._el("span", "drive-t", "Last drive"),
          this._el("span", "drive-s", driveSummary)
        );
        driveBtn.addEventListener("click", () => this._moreInfo(ids.last_drive_distance));
        card.append(driveBtn);
      }

      // Action chips + Full Dashboard link
      const actions = this._el("div", "actions");
      const chips = this._el("div", "chips");

      const navBtn = this._el("button", "chip", "Navigate Home");
      navBtn.type = "button";
      navBtn.addEventListener("click", () => {
        if (!this._hass) return;
        const data = { zone: "zone.home" };
        if (this._deviceId) data.device_id = this._deviceId;
        this._hass.callService("starpilot", "send_destination", data);
      });
      chips.append(navBtn);

      if (
        ids.capture_wide_snapshot &&
        states.online?.state === "on" &&
        states.vehicle_state?.state === "parked"
      ) {
        const snapBtn = this._el("button", "chip", "Snapshot");
        snapBtn.type = "button";
        snapBtn.addEventListener("click", () => {
          this._hass?.callService("button", "press", {
            entity_id: ids.capture_wide_snapshot,
          });
        });
        chips.append(snapBtn);
      }

      if (ids.refresh) {
        const syncBtn = this._el("button", "chip", "Sync");
        syncBtn.type = "button";
        syncBtn.addEventListener("click", () => {
          this._hass?.callService("button", "press", { entity_id: ids.refresh });
        });
        chips.append(syncBtn);
      }

      const dashBtn = this._el("button", "dash-link", "Full Dashboard →");
      dashBtn.type = "button";
      dashBtn.addEventListener("click", () => {
        const target = this._config?.dashboard_path || "/starpilot-galaxy";
        window.history.pushState(null, "", target);
        window.dispatchEvent(new Event("location-changed"));
      });

      actions.append(chips, dashBtn);
      card.append(actions);

      this.shadowRoot.replaceChildren(style, card);
    }

    _metricTile(label, value, sub, entityId) {
      const btn = this._el("button", "metric");
      btn.type = "button";
      btn.append(
        this._el("div", "metric-k", label),
        this._el("div", "metric-v", value),
        this._el("div", "metric-s", sub)
      );
      btn.addEventListener("click", () => this._moreInfo(entityId));
      return btn;
    }
  }

  if (!customElements.get("starpilot-card")) {
    customElements.define("starpilot-card", StarPilotCard);
    window.customCards = window.customCards || [];
    window.customCards.push({
      type: "starpilot-card",
      name: "StarPilot Summary",
      description:
        "Compact StarPilot vehicle summary card with ETA, 12V health, last drive, quick actions, and a link to the full StarPilot dashboard.",
    });
  }
})();
