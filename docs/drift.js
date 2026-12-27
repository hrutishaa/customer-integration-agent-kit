/* Same checks as agentkit.drift: mapping source fields vs a CSV/JSON export.
   Used by the live demo and by tests/test_drift.py (Node). */
(function (root) {
  const TRUE = new Set(["true", "yes", "y", "1", "t"]);
  const FALSE = new Set(["false", "no", "n", "0", "f"]);
  const BOOL_WORDS = new Set(["true", "yes", "y", "t", "false", "no", "n", "f"]);
  const DATE_RE = /^\d{4}-\d{2}-\d{2}/;
  const TEMPLATE_RE = /\{([^{}]+)\}/g;
  const DEFAULT_NULL_JUMP = 0.25;

  function isNull(v) {
    return v === null || v === undefined || (typeof v === "string" && v.trim() === "");
  }

  function flatten(row, prefix) {
    const out = {};
    for (const [k, v] of Object.entries(row || {})) {
      const path = prefix ? prefix + "." + k : k;
      if (v && typeof v === "object" && !Array.isArray(v)) Object.assign(out, flatten(v, path));
      else out[path] = v;
    }
    return out;
  }

  function toInt(v) {
    if (typeof v === "number") {
      if (!Number.isInteger(v)) throw new Error("not int");
      return v;
    }
    const n = Number(String(v).replace(/,/g, "").trim());
    if (!Number.isFinite(n) || !Number.isInteger(n)) throw new Error("not int");
    return n;
  }
  function toFloat(v) {
    if (typeof v === "number") return v;
    const n = Number(String(v).replace(/,/g, "").replace(/\$/g, "").trim());
    if (!Number.isFinite(n)) throw new Error("not float");
    return n;
  }
  function toBool(v) {
    if (typeof v === "boolean") return v;
    const t = String(v).trim().toLowerCase();
    if (TRUE.has(t)) return true;
    if (FALSE.has(t)) return false;
    throw new Error("not bool");
  }
  function toDate(v) {
    const t = String(v).trim().slice(0, 10);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(t)) throw new Error("not date");
    return t;
  }
  const CASTS = {str: v => String(v), int: toInt, float: toFloat, bool: toBool, date: toDate};

  function inferValueType(value) {
    if (typeof value === "boolean") return "bool";
    if (typeof value === "number") return Number.isInteger(value) ? "int" : "float";
    if (typeof value !== "string") return typeof value;
    const text = value.trim();
    if (DATE_RE.test(text)) {
      try { toDate(text); return "date"; } catch (e) { /* fall through */ }
    }
    try { toInt(text); return "int"; } catch (e) { /* fall through */ }
    try { toFloat(text); return "float"; } catch (e) { /* fall through */ }
    if (BOOL_WORDS.has(text.toLowerCase())) return "bool";
    return "str";
  }

  function inferColumnType(values) {
    const types = values.filter(v => !isNull(v)).map(inferValueType);
    if (!types.length) return "empty";
    const uniq = [...new Set(types)];
    if (uniq.length === 1) return uniq[0];
    if (uniq.every(t => t === "int" || t === "float")) return "float";
    return "mixed";
  }

  function expectedFields(mapping) {
    const grouped = {};
    for (const [target, spec] of Object.entries(mapping.fields || {})) {
      const sources = [];
      if (spec.from) sources.push(spec.from);
      else if (spec.compute) {
        for (const m of spec.compute.matchAll(TEMPLATE_RE)) sources.push(m[1].trim());
      }
      for (const name of sources) {
        const slot = grouped[name] || {required: false, cast: null, targets: []};
        slot.required = slot.required || !!spec.required;
        if (spec.cast && !slot.cast) slot.cast = spec.cast;
        slot.targets.push(target);
        grouped[name] = slot;
      }
    }
    return grouped;
  }

  function profileFields(rows, expected) {
    const names = new Set(Object.keys(expected));
    for (const row of rows) for (const k of Object.keys(row)) names.add(k);
    const profiles = {};
    const n = rows.length;
    for (const name of [...names].sort()) {
      const values = rows.map(r => r[name]);
      const nulls = values.filter(isNull).length;
      const present = values.filter(v => !isNull(v));
      const cast = expected[name] ? expected[name].cast : null;
      let failures = 0;
      const examples = [];
      if (cast) {
        for (const value of present) {
          try { CASTS[cast](value); }
          catch (e) {
            failures++;
            if (examples.length < 3) examples.push(JSON.stringify(value));
          }
        }
      }
      profiles[name] = {
        name, rows: n, nulls, inferred_type: inferColumnType(present),
        cast_failures: failures, examples, null_rate: n ? nulls / n : 0,
      };
    }
    return profiles;
  }

  const KIND_ORDER = ["empty_sample", "missing_required", "type_change", "null_jump",
                      "missing_optional", "new_field", "empty_baseline"];

  function detectDrift(mapping, rows, opts) {
    opts = opts || {};
    const live = (rows || []).map(r => flatten(r));
    const report = {
      mapping: mapping.name || "mapping",
      sample: opts.sample || "sample",
      baseline: opts.baseline || null,
      rows: live.length,
      findings: [],
      fields: {},
    };
    if (!live.length) {
      report.findings.push({severity: "break", kind: "empty_sample", field: "*",
                            detail: "sample has no rows"});
      report.ok = false;
      report.breaking = 1;
      report.warnings = 0;
      return report;
    }
    const expected = expectedFields(mapping);
    const liveNames = new Set();
    for (const row of live) for (const k of Object.keys(row)) liveNames.add(k);
    report.fields = profileFields(live, expected);

    for (const [name, spec] of Object.entries(expected)) {
      if (!liveNames.has(name)) {
        report.findings.push({
          severity: spec.required ? "break" : "warn",
          kind: spec.required ? "missing_required" : "missing_optional",
          field: name,
          detail: "column not in the export (needed for " + spec.targets.join(", ") + ")",
        });
        continue;
      }
      const profile = report.fields[name];
      if (spec.cast && profile.cast_failures) {
        const shown = profile.examples.join(", ");
        const nonempty = live.length - profile.nulls;
        report.findings.push({
          severity: "break", kind: "type_change", field: name,
          detail: "expected " + spec.cast + ", " + profile.cast_failures + "/" + nonempty +
                  " values cannot cast (e.g. " + shown + ")",
        });
      }
    }
    for (const name of [...liveNames].filter(n => !(n in expected)).sort()) {
      report.findings.push({
        severity: "warn", kind: "new_field", field: name,
        detail: "in the export, not used by the mapping",
      });
    }

    if (opts.baselineRows) {
      const base = opts.baselineRows.map(r => flatten(r));
      if (!base.length) {
        report.findings.push({severity: "warn", kind: "empty_baseline", field: "*",
                              detail: "baseline has no rows; skipped null-rate compare"});
      } else {
        const jumpLimit = opts.nullJump == null ? DEFAULT_NULL_JUMP : opts.nullJump;
        const baseProfiles = profileFields(base, expected);
        for (const [name, spec] of Object.entries(expected)) {
          // a missing column is already reported; don't also call it a 100% null jump
          if (!liveNames.has(name) || !baseProfiles[name]) continue;
          const before = baseProfiles[name], after = report.fields[name];
          const jump = after.null_rate - before.null_rate;
          if (jump >= jumpLimit) {
            report.findings.push({
              severity: spec.required ? "break" : "warn",
              kind: "null_jump", field: name,
              detail: "null rate " + Math.round(before.null_rate * 100) + "% -> " +
                      Math.round(after.null_rate * 100) + "% (jump " +
                      Math.round(jump * 100) + "%, limit " + Math.round(jumpLimit * 100) + "%)",
            });
          }
          if (before.inferred_type !== "empty" && before.inferred_type !== "mixed" &&
              after.inferred_type !== "empty" &&
              before.inferred_type !== after.inferred_type &&
              !(spec.cast && after.cast_failures)) {
            report.findings.push({
              severity: (spec.required || spec.cast) ? "break" : "warn",
              kind: "type_change", field: name,
              detail: "inferred type " + before.inferred_type + " -> " + after.inferred_type,
            });
          }
        }
      }
    }

    report.findings.sort((a, b) => {
      const sa = a.severity === "break" ? 0 : 1, sb = b.severity === "break" ? 0 : 1;
      if (sa !== sb) return sa - sb;
      const ka = KIND_ORDER.indexOf(a.kind), kb = KIND_ORDER.indexOf(b.kind);
      if (ka !== kb) return (ka < 0 ? 9 : ka) - (kb < 0 ? 9 : kb);
      return a.field < b.field ? -1 : a.field > b.field ? 1 : 0;
    });
    report.breaking = report.findings.filter(f => f.severity === "break").length;
    report.warnings = report.findings.filter(f => f.severity === "warn").length;
    report.ok = report.breaking === 0;
    return report;
  }

  function parseCsv(text) {
    const lines = text.replace(/\r\n/g, "\n").trim().split("\n");
    if (!lines.length || !lines[0]) return [];
    const split = line => {
      const out = [];
      let cur = "", q = false;
      for (let i = 0; i < line.length; i++) {
        const c = line[i];
        if (q) {
          if (c === '"' && line[i + 1] === '"') { cur += '"'; i++; }
          else if (c === '"') q = false;
          else cur += c;
        } else if (c === '"') q = true;
        else if (c === ",") { out.push(cur); cur = ""; }
        else cur += c;
      }
      out.push(cur);
      return out;
    };
    const hdr = split(lines[0]);
    return lines.slice(1).filter(Boolean).map(line => {
      const cols = split(line);
      const row = {};
      hdr.forEach((h, i) => { row[h] = cols[i] == null ? "" : cols[i]; });
      return row;
    });
  }

  const api = {detectDrift, expectedFields, parseCsv, flatten, inferColumnType, isNull};
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.AgentkitDrift = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
