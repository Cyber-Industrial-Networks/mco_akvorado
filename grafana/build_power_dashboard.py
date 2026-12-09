#!/usr/bin/env python3
"""build_power_dashboard.py - generate grafana/dashboards/fleet-power.json.

Machine power on the UEs (IR1821 in the machines), for the install team to remediate:
power-on reboots, under-voltage warnings, measured supply voltage, 12 V vs 24 V systems.

Sources
  Graylog OpenSearch (graylog-os)
    reboots        %PNP-6-PNP_RELOAD_INFO_ENCODED ... "Power-on"  (logged once the router is back up)
    under-voltage  %IGNITION-4-IGN_UNDER_VOLTAGE                 (supply < 9 V for 20 s)
  fleet_monitoring Postgres (fleet-pg, read-only role fleet_grafana)
    cellwatch_power     input voltage + uptime of every reachable UE, every minute (fleet-cellwatch, SNMP)
    cellwatch_snapshot  per-minute tunnel reachability (offline minutes)
    grafana_ue          the UE register: machine (asset), status

    python3 grafana/build_power_dashboard.py     # writes dashboards/fleet-power.json
Test: python3 -I grafana/test_dashboards.py fleet-power (on fleet-mon, after deploying).
"""
import json
import os
import urllib.parse

from build_syslog_dashboard import COUNT, DS, GRAYLOG, UES, os_target, steps, terms

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboards", "fleet-power.json")
PG = {"type": "grafana-postgresql-datasource", "uid": "fleet-pg"}
MIXED = {"type": "datasource", "uid": "-- Mixed --"}
DASHBOARD_DS = {"type": "datasource", "uid": "-- Dashboard --"}

REBOOT_Q = f'cisco_event:"PNP-6-PNP_RELOAD_INFO_ENCODED" AND message:"Power-on" AND {UES}'
UV_Q = f'cisco_event:"IGNITION-4-IGN_UNDER_VOLTAGE" AND {UES}'
LAST_24H = " AND timestamp:[now-24h TO now]"     # inside a 7-day panel
SYSTEM_24V_MV = 18000                            # as cellwatch/power_logic.py
UE_RENAME = {"id": "renameByRegex", "options": {"regex": "^yau-mco-flt-ue(\\d+)$", "renamePattern": "UE$1"}}

panels = []
_y = [0]


def place(panel, x, w, h):
    panel["gridPos"] = {"x": x, "y": _y[0], "w": w, "h": h}
    panel["id"] = len(panels) + 1
    panels.append(panel)
    return panel


def row_of(items, h):
    x = 0
    for p, w in items:
        place(p, x, w, h)
        x += w
    _y[0] += h


def heading(title):
    place({"type": "row", "title": title, "collapsed": False, "panels": []}, 0, 24, 1)
    _y[0] += 1


def pg(sql, ref="A", fmt="table"):
    return {"refId": ref, "datasource": PG, "editorMode": "code", "rawQuery": True,
            "format": fmt, "rawSql": sql.strip()}


def os_hist(query, interval, top=None, ref="A"):
    hist = {"id": "9", "type": "date_histogram", "field": "timestamp",
            "settings": {"interval": interval, "min_doc_count": "0", "trimEdges": "0"}}
    return os_target(query, COUNT, ([terms("source", top)] if top else []) + [hist], ref=ref)


def graylog_search(lucene):
    """Data link: this UE's events in Graylog over the panel's time range."""
    q = urllib.parse.quote(lucene.replace(f" AND {UES}", ""), safe="")
    return {"title": "Open in Graylog", "targetBlank": True,
            "url": (GRAYLOG + "/search?q=source%3A${__data.fields.source}%20AND%20" + q +
                    "&rangetype=absolute&from=${__from:date:iso}&to=${__to:date:iso}")}


def stat(title, target, calc, desc, thresholds, window, unit="short"):
    return {"type": "stat", "title": title, "description": desc, "datasource": target["datasource"],
            "targets": [target], "timeFrom": window, "hideTimeOverride": False,
            "fieldConfig": {"defaults": {"unit": unit, "decimals": 0, "color": {"mode": "thresholds"},
                                         "thresholds": thresholds, "noValue": "0"}, "overrides": []},
            "options": {"reduceOptions": {"calcs": [calc], "fields": "", "values": False},
                        "colorMode": "background", "graphMode": "none", "textMode": "value",
                        "justifyMode": "center", "wideLayout": True}}


def bars(title, target, desc, window, interval):
    return {"type": "timeseries", "title": title, "description": desc, "datasource": DS,
            "timeFrom": window, "interval": interval, "targets": [target], "transformations": [UE_RENAME],
            "fieldConfig": {"defaults": {"unit": "short", "decimals": 0, "custom": {
                "drawStyle": "bars", "fillOpacity": 85, "gradientMode": "hue", "lineWidth": 0,
                "stacking": {"mode": "normal", "group": "A"}, "showPoints": "never", "axisSoftMin": 0}},
                "overrides": []},
            "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": ["sum"],
                                   "sortBy": "Total", "sortDesc": True},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def volts(title, sql, desc, window=None, interval="1m"):
    p = {"type": "timeseries", "title": title, "description": desc, "datasource": PG, "interval": interval,
         "targets": [pg(sql, fmt="time_series")],
         "fieldConfig": {"defaults": {"unit": "volt", "decimals": 2, "custom": {
             "drawStyle": "line", "lineWidth": 1, "fillOpacity": 0, "showPoints": "never",
             "spanNulls": False, "axisLabel": "supply (V)"},
             "thresholds": steps(("transparent", None), ("red", 9)),
             "color": {"mode": "palette-classic"}}, "overrides": []},
         "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": ["min", "mean", "max"],
                                "sortBy": "Min", "sortDesc": False},
                     "tooltip": {"mode": "multi", "sort": "asc"}}}
    if window:
        p["timeFrom"] = window
    return p


# ------------------------------------------------------------------ SQL
# Typical supply = median of the last 7 days; >= 18 V is a 24 V machine.
SYSTEM_SQL = f"""
WITH s AS (
  SELECT ue, percentile_cont(0.5) WITHIN GROUP (ORDER BY input_mv) AS typ_mv
  FROM cellwatch_power WHERE "time" > now() - interval '7 days' AND input_mv IS NOT NULL GROUP BY ue)
SELECT count(*) FILTER (WHERE typ_mv >= {SYSTEM_24V_MV}) AS "24 V",
       count(*) FILTER (WHERE typ_mv >= 5000 AND typ_mv < {SYSTEM_24V_MV}) AS "12 V"
FROM s"""

DIPS_SQL = """
WITH s AS (
  SELECT ue, percentile_cont(0.5) WITHIN GROUP (ORDER BY input_mv) AS typ_mv,
         min(input_mv) FILTER (WHERE "time" > now() - interval '24 hours') AS min24
  FROM cellwatch_power WHERE "time" > now() - interval '7 days' AND input_mv IS NOT NULL GROUP BY ue)
SELECT count(*) AS "UEs" FROM s WHERE min24 < 0.85 * typ_mv"""

UE_SQL = f"""
WITH p AS (
  SELECT ue,
         (array_agg(input_mv ORDER BY "time" DESC))[1] AS now_mv,
         (array_agg(uptime_s ORDER BY "time" DESC))[1] AS uptime_s,
         max("time") AS last_read,
         percentile_cont(0.5) WITHIN GROUP (ORDER BY input_mv) AS typ_mv,
         min(input_mv) FILTER (WHERE "time" > now() - interval '24 hours') AS min24,
         min(input_mv) AS min7, max(input_mv) AS max7
  FROM cellwatch_power
  WHERE "time" > now() - interval '7 days' AND input_mv IS NOT NULL
  GROUP BY ue),
r AS (
  SELECT ue, count(*) FILTER (WHERE loopback_ok IS FALSE) AS down_min
  FROM cellwatch_snapshot WHERE "time" > now() - interval '24 hours' GROUP BY ue)
SELECT 'yau-mco-flt-ue' || lpad(u.ue::text, 3, '0') AS source,
       'UE' || lpad(u.ue::text, 3, '0') AS "UE",
       u.asset AS "Machine",
       substring(upper(u.asset) from '^[A-Z]+') AS "Type",
       CASE WHEN p.typ_mv >= {SYSTEM_24V_MV} THEN '24 V' WHEN p.typ_mv >= 5000 THEN '12 V' END AS "System",
       round(p.now_mv / 1000.0, 2) AS "Volts now",
       round(p.typ_mv::numeric / 1000.0, 2) AS "Typical",
       round(p.min24 / 1000.0, 2) AS "Lowest 24h",
       round(100.0 * p.min24 / nullif(p.typ_mv, 0)) AS "Lowest 24h %",
       round(p.min7 / 1000.0, 2) AS "Lowest 7d",
       round(p.max7 / 1000.0, 2) AS "Highest 7d",
       p.uptime_s AS "Up for",
       r.down_min AS "Offline 24h",
       p.last_read AS "Last reading"
FROM grafana_ue u
LEFT JOIN p ON p.ue = u.ue
LEFT JOIN r ON r.ue = u.ue
WHERE u.status NOT IN ('retired', 'unallocated') OR p.ue IS NOT NULL
ORDER BY u.ue"""


def worst_sql(window, bucket, n=8):
    """Voltage of the n UEs whose lowest reading fell furthest below their typical level."""
    return f"""
WITH s AS (
  SELECT ue, min(input_mv)::float / nullif(percentile_cont(0.5) WITHIN GROUP (ORDER BY input_mv), 0) AS dip
  FROM cellwatch_power WHERE "time" > now() - interval '{window}' AND input_mv IS NOT NULL
  GROUP BY ue ORDER BY dip ASC NULLS LAST LIMIT {n})
SELECT time_bucket('{bucket}', c."time") AS "time",
       'UE' || lpad(c.ue::text, 3, '0') || coalesce(' ' || u.asset, '') AS metric,
       min(c.input_mv) / 1000.0 AS value
FROM cellwatch_power c JOIN s ON s.ue = c.ue LEFT JOIN grafana_ue u ON u.ue = c.ue
WHERE c."time" > now() - interval '{window}' AND c.input_mv IS NOT NULL
GROUP BY 1, 2 ORDER BY 1"""


PICKED_SQL = """
SELECT $__timeGroupAlias(c."time", $__interval),
       'UE' || lpad(c.ue::text, 3, '0') || coalesce(' ' || u.asset, '') AS metric,
       min(c.input_mv) / 1000.0 AS value
FROM cellwatch_power c LEFT JOIN grafana_ue u ON u.ue = c.ue
WHERE $__timeFilter(c."time") AND c.ue IN ($ue) AND c.input_mv IS NOT NULL
GROUP BY 1, 2 ORDER BY 1"""

# ------------------------------------------------------------------ how to read
place({"type": "text", "title": "How to read this", "options": {"mode": "markdown", "content": """
**Reboots** = the router lost power and started again (syslog "Power-on" reload reason). **Under-voltage** = the
router saw its supply below 9 V for 20 s. **Volts** = the router's input voltage, read every minute while it is reachable.

* **Many reboots, no under-voltage, normal voltage between them** - the supply is *cut*, not sagging: connector,
  fuse, ignition-switched or shared feed, chafed wiring. Check the feed from the battery / isolator.
* **Under-voltage warnings, low "Lowest" voltages** - the supply *sags*: battery, charging, a thin or long feed,
  or a circuit shared with the starter (dips while cranking).
* **12 V machines** should read ~13.8-14.4 V with the engine running and ~12.6 V when off; **24 V** ~27-28 V and ~25 V.
  A "Highest 7d" well below the running level means no charging voltage reached the router.
* **Offline 24h** = minutes the UE's tunnel was down (engine off, out of coverage, or no power).

Machine = the fleet-monitor UE register. Bars use the UE's syslog; voltages come from fleet-cellwatch (SNMP).
"""}}, 0, 24, 6)
_y[0] += 6

# ------------------------------------------------------------------ overview
heading("Overview")
REBOOT_STEPS = steps(("green", None), ("yellow", 1), ("orange", 20), ("red", 100))
row_of([
    (stat("Power-on reboots - 24h", os_hist(REBOOT_Q, "1h"), "sum",
          "UE reboots after a power loss, last 24 hours.", REBOOT_STEPS, "24h"), 4),
    (stat("Power-on reboots - 7d", os_hist(REBOOT_Q, "1d"), "sum",
          "UE reboots after a power loss, last 7 days.", steps(("green", None), ("yellow", 1), ("orange", 100),
                                                               ("red", 500)), "7d"), 4),
    (stat("UEs rebooting - 7d", os_target(REBOOT_Q, COUNT, [terms("source")]), "count",
          "UEs with at least one power-on reboot in the last 7 days.",
          steps(("green", None), ("yellow", 1), ("orange", 10)), "7d"), 4),
    (stat("UEs with under-voltage - 7d", os_target(UV_Q, COUNT, [terms("source")]), "count",
          "UEs that logged supply under-voltage (< 9 V for 20 s) in the last 7 days.",
          steps(("green", None), ("orange", 1), ("red", 10)), "7d"), 4),
    (stat("UEs dipping > 15% - 24h", pg(DIPS_SQL), "lastNotNull",
          "UEs whose lowest reading in the last 24 hours was more than 15% below their typical voltage.",
          steps(("green", None), ("orange", 1), ("red", 10)), "24h"), 4),
    ({**stat("12 V / 24 V machines", pg(SYSTEM_SQL), "lastNotNull",
             "UEs by machine electrical system, from their typical (median) supply over 7 days.",
             steps(("blue", None)), "7d"),
      "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                  "colorMode": "background", "graphMode": "none", "textMode": "value_and_name",
                  "justifyMode": "center", "orientation": "horizontal", "wideLayout": True}}, 4),
], 4)

# ------------------------------------------------------------------ remediation list
heading("Remediation list (7 days)")
COUNTS = {"B": ("Reboots 7d", REBOOT_Q), "C": ("Reboots 24h", REBOOT_Q + LAST_24H),
          "D": ("Under-voltage 7d", UV_Q), "E": ("Under-voltage 24h", UV_Q + LAST_24H)}
ORDER = ["UE", "Machine", "Type", "System", "Reboots 24h", "Reboots 7d", "Under-voltage 24h", "Under-voltage 7d",
         "Volts now", "Typical", "Lowest 24h", "Lowest 24h %", "Lowest 7d", "Highest 7d", "Up for",
         "Offline 24h", "Last reading"]


def coloured(name, thresholds, unit=None):
    props = [{"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}},
             {"id": "color", "value": {"mode": "thresholds"}}, {"id": "thresholds", "value": thresholds}]
    if unit:
        props.append({"id": "unit", "value": unit})
    return {"matcher": {"id": "byName", "options": name}, "properties": props}


def unit(name, u, decimals=None):
    props = [{"id": "unit", "value": u}] + ([{"id": "decimals", "value": decimals}] if decimals is not None else [])
    return {"matcher": {"id": "byName", "options": name}, "properties": props}


remediation = place({
    "type": "table", "title": "UEs by power problems", "datasource": MIXED, "timeFrom": "7d",
    "description": "Every UE in service, worst first. Reboots and under-voltage from syslog; voltages from the router "
                   "(read every minute while reachable). Click a column header to sort, the funnel to filter. "
                   "Click a UE to open its power events in Graylog.",
    "targets": [pg(UE_SQL)] + [dict(os_target(q, COUNT, [terms("source")], ref=ref)) for ref, (_n, q) in COUNTS.items()],
    "transformations": (
        [{"id": "organize", "filter": {"id": "byRefId", "options": ref},
          "options": {"renameByName": {"Count": name}}} for ref, (name, _q) in COUNTS.items()]
        + [{"id": "joinByField", "options": {"byField": "source", "mode": "outerTabular"}},
           {"id": "organize", "options": {"excludeByName": {"source": True},
                                          "indexByName": {n: i for i, n in enumerate(ORDER)}}},
           {"id": "sortBy", "options": {"sort": [{"field": "Reboots 7d", "desc": True}]}}]),
    "fieldConfig": {"defaults": {"custom": {"filterable": True, "align": "auto"}}, "overrides": [
        coloured("Reboots 24h", REBOOT_STEPS), coloured("Reboots 7d", steps(("green", None), ("yellow", 1),
                                                                           ("orange", 10), ("red", 50))),
        coloured("Under-voltage 24h", steps(("green", None), ("orange", 1), ("red", 5))),
        coloured("Under-voltage 7d", steps(("green", None), ("orange", 1), ("red", 10))),
        coloured("Lowest 24h %", steps(("red", None), ("orange", 75), ("green", 85)), "percent"),
        *(unit(n, "volt", 2) for n in ("Volts now", "Typical", "Lowest 24h", "Lowest 7d", "Highest 7d")),
        unit("Up for", "dtdurations"), unit("Offline 24h", "m"), unit("Last reading", "dateTimeFromNow"),
        *({"matcher": {"id": "byName", "options": n}, "properties": [{"id": "noValue", "value": "0"}]}
          for n in ("Reboots 24h", "Reboots 7d", "Under-voltage 24h", "Under-voltage 7d")),
        {"matcher": {"id": "byName", "options": "UE"}, "properties": [
            {"id": "links", "value": [graylog_search(
                f'(({REBOOT_Q}) OR cisco_event:"IGNITION-4-IGN_UNDER_VOLTAGE")')]}]},
        {"matcher": {"id": "byName", "options": "System"}, "properties": [
            {"id": "mappings", "value": [{"type": "value", "options": {
                "12 V": {"color": "purple", "index": 0}, "24 V": {"color": "blue", "index": 1}}}]},
            {"id": "custom.cellOptions", "value": {"type": "color-text"}}]},
    ]},
    "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}}}, 0, 24, 16)
_y[0] += 16

by_type = {
    "type": "barchart", "title": "Reboots by machine type - 7d", "datasource": DASHBOARD_DS,
    "description": "Power-on reboots in the last 7 days, summed by machine type (asset prefix: DZ dozer, "
                   "DT dump truck, ST ..., P in-cab WiFi). Blank = no asset in the UE register.",
    "targets": [{"refId": "A", "datasource": DASHBOARD_DS, "panelId": remediation["id"], "withTransforms": True}],
    "transformations": [
        {"id": "groupBy", "options": {"fields": {
            "Type": {"aggregations": [], "operation": "groupby"},
            "Reboots 7d": {"aggregations": ["sum"], "operation": "aggregate"},
            "UE": {"aggregations": ["count"], "operation": "aggregate"}}}},
        {"id": "organize", "options": {"renameByName": {"Reboots 7d (sum)": "Reboots 7d", "UE (count)": "UEs"}}},
        {"id": "sortBy", "options": {"sort": [{"field": "Reboots 7d", "desc": True}]}}],
    "fieldConfig": {"defaults": {"unit": "short", "decimals": 0, "color": {"mode": "palette-classic"}},
                    "overrides": []},
    "options": {"orientation": "horizontal", "xField": "Type", "showValue": "always", "groupWidth": 0.7,
                "barWidth": 0.9, "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                "tooltip": {"mode": "multi"}}}
by_system = json.loads(json.dumps(by_type))
by_system.update(title="Reboots by electrical system - 7d",
                 description="Power-on reboots in the last 7 days by the machine's electrical system (from the "
                             "router's typical supply voltage). Blank = no voltage reading yet.")
by_system["transformations"][0]["options"]["fields"]["System"] = by_system["transformations"][0]["options"][
    "fields"].pop("Type")
by_system["options"]["xField"] = "System"
row_of([(by_type, 14), (by_system, 10)], 8)

# ------------------------------------------------------------------ reboots
heading("Power-on reboots")
row_of([
    (bars("Reboots per hour - 24h", os_hist(REBOOT_Q, "1h", top=15),
          "Power-on reboots per UE per hour, top 15 UEs.", "24h", "1h"), 12),
    (bars("Reboots per day - 7d", os_hist(REBOOT_Q, "1d", top=15),
          "Power-on reboots per UE per day (UTC days), top 15 UEs.", "7d", "1d"), 12),
], 9)

# ------------------------------------------------------------------ under-voltage
heading("Under-voltage warnings")
row_of([
    (bars("Under-voltage per hour - 24h", os_hist(UV_Q, "1h", top=15),
          "Under-voltage warnings (< 9 V for 20 s) per UE per hour, top 15 UEs.", "24h", "1h"), 12),
    (bars("Under-voltage per day - 7d", os_hist(UV_Q, "1d", top=15),
          "Under-voltage warnings per UE per day (UTC days), top 15 UEs.", "7d", "1d"), 12),
], 9)

# ------------------------------------------------------------------ voltage
heading("Supply voltage")
row_of([
    (volts("Deepest dips - 24h", worst_sql("24 hours", "5 minutes"),
           "The 8 UEs whose lowest reading fell furthest below their typical voltage (lowest per 5 min). "
           "Gaps = router unreachable (off, out of coverage, or no power).", window="24h"), 12),
    (volts("Deepest dips - 7d", worst_sql("7 days", "30 minutes"),
           "As left, over 7 days (lowest per 30 min).", window="7d"), 12),
], 10)
row_of([
    (volts("Voltage by UE (pick UEs at the top)", PICKED_SQL,
           "Lowest reading per interval for the UEs chosen in the UE picker; follows the dashboard time range."), 24),
], 10)

dashboard = {
    "uid": "fleet-power",
    "title": "Fleet power",
    "tags": ["graylog", "fleet", "power"],
    "timezone": "browser",
    "editable": True,
    "graphTooltip": 1,
    "refresh": "5m",
    "time": {"from": "now-24h", "to": "now"},
    "schemaVersion": 39,
    "description": "Machine power on the UEs: reboots, under-voltage, supply voltage, 12 V vs 24 V. For the install team.",
    "links": [
        {"type": "link", "title": "Fleet events", "url": "/d/fleet-events", "icon": "dashboard", "keepTime": True},
        {"type": "link", "title": "Fleet syslog", "url": "/d/fleet-syslog", "icon": "dashboard", "keepTime": True},
        {"type": "link", "title": "Graylog", "url": GRAYLOG + "/", "icon": "external link", "targetBlank": True},
    ],
    "templating": {"list": [{
        "name": "ue", "label": "UE", "type": "query", "datasource": PG, "refresh": 1, "sort": 0,
        "query": ("SELECT 'UE' || lpad(ue::text, 3, '0') || coalesce(' ' || asset, '') AS __text, ue AS __value "
                  "FROM grafana_ue WHERE status NOT IN ('retired', 'unallocated') ORDER BY ue"),
        "multi": True, "includeAll": False,
        "current": {"selected": True, "text": ["UE044 DZ328", "UE061 DZ325"], "value": ["44", "61"]}}]},
    "panels": panels,
}

if __name__ == "__main__":
    with open(OUT, "w") as f:
        json.dump(dashboard, f, indent=2)
        f.write("\n")
    print(f"wrote {OUT}: {len(panels)} panels")
