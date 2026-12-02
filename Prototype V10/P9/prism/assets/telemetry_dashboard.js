"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const number = (value) => Number(value || 0).toLocaleString();
  const seconds = (value) => `${Number(value || 0).toFixed(2)} s`;

  function render(stats) {
    $("ai-requests").textContent = number(stats.ai_requests);
    $("ai-rate").textContent = number(stats.ai_requests_per_minute);
    $("ai-avg").textContent = seconds(stats.ai_avg_latency_sec);
    $("ai-p95").textContent = seconds(stats.ai_p95_latency_sec);
    $("ai-failed").textContent = number(stats.ai_failed_requests);
    $("telemetry-requests").textContent = number(stats.telemetry_requests);
    $("telemetry-rate").textContent = number(stats.telemetry_requests_per_minute);
    $("telemetry-avg").textContent = seconds(stats.telemetry_avg_latency_sec);
    $("telemetry-p95").textContent = seconds(stats.telemetry_p95_latency_sec);
    $("telemetry-failed").textContent = number(stats.telemetry_failed_requests);
    $("connection").textContent = "Live · local SQLite";
    $("updated").textContent = `Updated ${new Date().toLocaleTimeString()}`;
    $("error").textContent = "";

    const body = $("events");
    body.replaceChildren();
    if (!stats.recent_events || stats.recent_events.length === 0) {
      const row = body.insertRow();
      const cell = row.insertCell();
      cell.colSpan = 5;
      cell.className = "empty";
      cell.textContent = "No requests recorded yet. Use Distill, Spectrum, or wait for a heartbeat.";
      return;
    }

    for (const event of stats.recent_events) {
      const row = body.insertRow();
      for (const value of [
        event.time,
        event.source,
        event.feature,
        event.latency_sec === null ? "—" : seconds(event.latency_sec),
        event.status,
      ]) {
        row.insertCell().textContent = String(value ?? "—");
      }
      const status = row.cells[4].textContent.toLowerCase();
      row.cells[4].className = `status-${status}`;
    }
  }

  function connect() {
    if (!window.qt || !qt.webChannelTransport || !window.QWebChannel) {
      $("connection").textContent = "Dashboard bridge unavailable";
      $("error").textContent = "Could not connect to Prism's local metrics database.";
      return;
    }
    new QWebChannel(qt.webChannelTransport, (channel) => {
      const bridge = channel.objects.telemetryDashboard;
      bridge.statsReady.connect((payload) => {
        try {
          render(JSON.parse(payload));
        } catch (_error) {
          $("error").textContent = "Could not read dashboard metrics.";
        }
      });
      bridge.statsFailed.connect((message) => {
        $("connection").textContent = "Database unavailable";
        $("error").textContent = `Could not load local request metrics (${message}).`;
      });
      window.refreshTelemetryDashboard = () => bridge.refresh();
      bridge.refresh();
      window.setInterval(() => bridge.refresh(), 1000);
    });
  }

  connect();
})();
