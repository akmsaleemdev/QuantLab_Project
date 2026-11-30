"use strict";
const element = (tag, text, className) => {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
};
const time = (value) => value ? value.replace("T", " ").replace("Z", "") : "—";
async function refresh() {
  try {
    const response = await fetch("/api/status", {cache: "no-store"});
    if (!response.ok) throw new Error("Unable to load status. Refresh the page to sign in again.");
    const data = await response.json();
    document.getElementById("health").textContent = data.healthy ? "Monitoring active" : "Checks interrupted";
    document.getElementById("available").textContent = data.sites.filter(s => s.status === "UP").length + " / " + data.sites.length;
    document.getElementById("interval").textContent = data.interval + " s";
    document.getElementById("count").textContent = data.alerts.length;
    const sites = data.sites.map(site => {
      const row = document.createElement("tr");
      const name = element("td", site.site);
      name.title = site.url;
      row.append(name);
      const status = document.createElement("td");
      status.append(element("span", site.status, "badge " + site.status));
      row.append(status, element("td", site.status_code ?? "—"),
        element("td", site.response_ms == null ? "—" : site.response_ms + " ms"),
        element("td", site.uptime == null ? "—" : site.uptime.toFixed(2) + "%"),
        element("td", time(site.last_change)));
      row.title = site.error || "";
      return row;
    });
    document.getElementById("sites").replaceChildren(...sites);
    const alerts = data.alerts.map(alert => {
      const row = document.createElement("tr");
      row.append(element("td", time(alert.detected_at || alert.recovered_at)),
        element("td", alert.site),
        element("td", alert.event === "site_down" ? "Service degraded" : "Service restored"),
        element("td", alert.event === "site_down" ? alert.error : "Downtime " + alert.downtime_seconds + " s"));
      return row;
    });
    if (!alerts.length) {
      const cell = element("td", "No availability transitions recorded.");
      cell.colSpan = 4;
      const row = document.createElement("tr");
      row.append(cell);
      alerts.push(row);
    }
    document.getElementById("alerts").replaceChildren(...alerts);
    document.getElementById("updated").textContent = data.last_cycle ?
      "Last completed check " + time(data.last_cycle) + " UTC · Refreshes every 15 seconds" :
      "Waiting for the first check.";
    document.getElementById("error").textContent = "";
  } catch (error) {
    document.getElementById("error").textContent = error.message;
  } finally {
    setTimeout(refresh, 15000);
  }
}
refresh();
