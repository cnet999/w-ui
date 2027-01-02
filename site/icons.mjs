const paths = {
  user: "M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM4 21v-2a5 5 0 0 1 5-5h6a5 5 0 0 1 5 5v2",
  sliders: "M4 7h6m4 0h6M4 17h9m4 0h3 M10 5v4h4V5z M13 15v4h4v-4z",
  history: "M3 11a9 9 0 1 1 2 7M3 5v6h6m3-4v5l3 2",
  lock: "M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3m-4 5v2",
  globe:
    "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M3 12h18M12 3q-8 9 0 18 8-9 0-18",
  external: "M6 18 18 6M8 6h10v10",
  shield: "M12 2 4 5v7q0 6 8 10 8-4 8-10V5ZM8 12l3 3 5-6",
  panel: "M3 4h18v16H3ZM9 4v16",
  right: "m9 6 6 6-6 6",
  down: "m6 9 6 6 6-6",
  sync: "M3 10a9 9 0 0 1 16-4l2 3m0-6v6h-6m6 5a9 9 0 0 1-16 4l-2-3m0 6v-6h6",
  moon: "M20 15A9 9 0 0 1 9 3 9.3 9.3 0 1 0 20 15Z",
  sun: "M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1",
  logout: "M10 4H4v16h6m-1-8h12m-5-5 5 5-5 5",
  cpu: "M5 5h14v14H5ZM9 9h6v6H9ZM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0m-2 5 6 6",
  close: "M6 6l12 12M6 18 18 6",
  box: "M3 7l9-5 9 5v10l-9 5-9-5Zm0 0 9 5 9-5m-9 5v10M7.5 4.5l9 5",
  hammer: "M14 11 5 21l-3-3 10-9m-3-3 4-4 9 9-4 4-2-2 1-1-5-5-1 1z",
  download: "M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
  plus: "M5 12h14M12 5v14",
  check: "m4 12 5 5L20 6",
  terminal: "M3 4h18v16H3ZM7 9l3 3-3 3m6 0h4",
  network: "M9 3h6v5H9ZM3 16h6v5H3Zm12 0h6v5h-6Zm-3-8v4m-6 4v-4h12v4",
  chart: "M3 3v18h18M7 16v-4m5 4V6m5 10V9",
  copy: "M9 9h11v11H9ZM5 15H3V3h12v2",
  drive: "M3 14 6 5h12l3 9v5H3Zm0 0h18m-5 2.5h1",
  zap: "M14 2 4 14h7l-1 8 10-12h-7z",
  translate: "M3 6h12M9 3v3m3 0Q11 14 4 17m2-8 5 5m1 7 5-12 5 12m-8-4h6",
  filter: "M3 4h18l-7 8v6l-4 2v-8z",
  trash: "M4 6h16M9 6V3h6v3M6 6l1 15h10l1-15m-8 4v7m4-7v7",
  bell: "M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9M13.7 21a2 2 0 0 1-3.4 0",
  bookmark: "M6 3h12a1 1 0 0 1 1 1v17l-7-4-7 4V4a1 1 0 0 1 1-1Z",
  file: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Zm0 0v6h6",
  stop: "M6 6h12v12H6Z",
};
export const icon = (name) =>
  `<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[name] || paths.box}"/></svg>`;
export function mountIcons() {
  document
    .querySelectorAll("[data-icon]")
    .forEach((el) => (el.outerHTML = icon(el.dataset.icon)));
}
