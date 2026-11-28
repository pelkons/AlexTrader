// Account vs SPY/QQQ, all indexed to 100. One axis, thin lines, legend + end labels, crosshair tooltip.
(function () {
  const root = document.getElementById("chart");
  if (!root) return;
  const data = JSON.parse(root.dataset.points || "{}").points || [];
  if (data.length < 2) return;

  const series = [
    { key: "acct", name: root.dataset.label || "Account", color: "var(--s-acct)" },
    { key: "spy", name: "SPY", color: "var(--s-spy)" },
    { key: "qqq", name: "QQQ", color: "var(--s-qqq)" },
  ].filter((s) => data.some((d) => d[s.key] != null));

  function draw() {
  const W = Math.max(root.clientWidth, 280), H = W < 600 ? 220 : 300;
  const m = { t: 12, r: W < 600 ? 78 : 84, b: 28, l: 40 };
  const xs = (i) => m.l + (i / (data.length - 1)) * (W - m.l - m.r);
  const vals = data.flatMap((d) => series.map((s) => d[s.key]).filter((v) => v != null));
  let lo = Math.min(...vals, 100), hi = Math.max(...vals, 100);
  const pad = Math.max((hi - lo) * 0.1, 0.5);
  lo -= pad; hi += pad;
  const ys = (v) => m.t + (1 - (v - lo) / (hi - lo)) * (H - m.t - m.b);

  const ns = "http://www.w3.org/2000/svg";
  const el = (tag, attrs, parent) => {
    const e = document.createElementNS(ns, tag);
    for (const k in attrs) {
      const v = String(attrs[k]);
      // CSS variables only work through CSSOM; inline style attributes are blocked by the CSP
      if (v.startsWith("var(")) e.style.setProperty(k, v);
      else e.setAttribute(k, v);
    }
    if (parent) parent.appendChild(e);
    return e;
  };

  root.innerHTML = "";
  const legend = document.createElement("div");
  legend.className = "legend";
  series.forEach((s) => {
    const item = document.createElement("span");
    const sw = document.createElement("i");
    sw.style.background = s.color;
    item.append(sw, s.name);
    legend.appendChild(item);
  });
  root.appendChild(legend);

  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, role: "img", "aria-label": root.dataset.aria || "Account vs SPY and QQQ" }, root);
  const ticks = 4;
  for (let i = 0; i <= ticks; i++) {
    const v = lo + ((hi - lo) * i) / ticks;
    const y = ys(v);
    el("line", { x1: m.l, x2: W - m.r, y1: y, y2: y, stroke: "var(--grid)", "stroke-width": 1 }, svg);
    const t = el("text", { x: m.l - 6, y: y + 4, "text-anchor": "end", "font-size": 11, fill: "var(--muted)" }, svg);
    t.textContent = v.toFixed(1);
  }
  const base = el("line", { x1: m.l, x2: W - m.r, y1: ys(100), y2: ys(100), stroke: "var(--axis)", "stroke-width": 1 }, svg);
  [0, data.length - 1].forEach((i, k) => {
    const t = el("text", { x: xs(i), y: H - 8, "text-anchor": k ? "end" : "start", "font-size": 11, fill: "var(--muted)" }, svg);
    t.textContent = data[i].t;
  });

  series.forEach((s) => {
    const pts = data.map((d, i) => (d[s.key] == null ? null : `${xs(i)},${ys(d[s.key])}`)).filter(Boolean);
    el("polyline", { points: pts.join(" "), fill: "none", stroke: s.color, "stroke-width": 2,
      "stroke-linejoin": "round", "stroke-linecap": "round" }, svg);
  });
  // end labels: sorted by value and pushed apart so they never overlap
  const ends = series.map((s) => ({ s, v: data[data.length - 1][s.key] })).filter((e) => e.v != null)
    .map((e) => ({ ...e, y: ys(e.v) })).sort((a, b) => a.y - b.y);
  for (let i = 1; i < ends.length; i++) ends[i].y = Math.max(ends[i].y, ends[i - 1].y + 13);
  ends.forEach((e) => {
    const t = el("text", { x: W - m.r + 6, y: e.y + 4, "font-size": 11, fill: "var(--ink-2)" }, svg);
    t.textContent = `${e.s.name} ${(e.v - 100 >= 0 ? "+" : "") + (e.v - 100).toFixed(1)}%`;
  });

  const cross = el("line", { y1: m.t, y2: H - m.b, stroke: "var(--axis)", "stroke-width": 1, visibility: "hidden" }, svg);
  const dots = series.map((s) => el("circle", { r: 4, fill: s.color, stroke: "var(--surface)", "stroke-width": 2, visibility: "hidden" }, svg));
  const tip = document.createElement("div");
  tip.className = "tip";
  tip.hidden = true;
  root.appendChild(tip);
  const hit = el("rect", { x: m.l, y: m.t, width: W - m.l - m.r, height: H - m.t - m.b, fill: "transparent" }, svg);

  function show(evt) {
    const r = svg.getBoundingClientRect();
    const x = ((evt.clientX - r.left) / r.width) * W;
    const i = Math.max(0, Math.min(data.length - 1, Math.round(((x - m.l) / (W - m.l - m.r)) * (data.length - 1))));
    const d = data[i];
    cross.setAttribute("x1", xs(i)); cross.setAttribute("x2", xs(i)); cross.setAttribute("visibility", "visible");
    series.forEach((s, k) => {
      if (d[s.key] == null) return dots[k].setAttribute("visibility", "hidden");
      dots[k].setAttribute("cx", xs(i)); dots[k].setAttribute("cy", ys(d[s.key])); dots[k].setAttribute("visibility", "visible");
    });
    tip.innerHTML = `<b>${d.t}</b><br>` + series.filter((s) => d[s.key] != null)
      .map((s) => `${s.name}: ${(d[s.key] - 100 >= 0 ? "+" : "") + (d[s.key] - 100).toFixed(2)}%`).join("<br>");
    tip.hidden = false;
    const px = (xs(i) / W) * r.width;
    tip.style.left = Math.min(px + 12, r.width - tip.offsetWidth - 4) + "px";
    tip.style.top = legend.offsetHeight + 8 + "px";
  }
  function hide() {
    tip.hidden = true; cross.setAttribute("visibility", "hidden");
    dots.forEach((d) => d.setAttribute("visibility", "hidden"));
  }
  hit.addEventListener("pointermove", show);
  hit.addEventListener("pointerleave", hide);
  }
  draw();
  let timer;
  window.addEventListener("resize", () => { clearTimeout(timer); timer = setTimeout(draw, 150); });
})();
