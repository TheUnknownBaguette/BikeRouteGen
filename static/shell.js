// App-shell chrome (static file so the CSP can stay script-src 'self').
//  - Scroll edges: the panel's header and action bar float over the scrolling
//    content as translucent bars; they only show their edge (blur + hairline) while
//    content is actually underneath them, instead of a permanent divider.
//  - iOS Safari only applies :active (the press feedback on buttons, chips and
//    cards) when the page has a touch listener, so register an empty one.
(function () {
  document.addEventListener("touchstart", function () {}, { passive: true });

  var body = document.getElementById("panel-body");
  var panel = body && body.closest(".panel");
  if (!panel) return;
  var queued = false;
  function update() {
    queued = false;
    var top = body.scrollTop;
    panel.classList.toggle("edge-top", top > 2);
    panel.classList.toggle("edge-bottom", body.scrollHeight - top - body.clientHeight > 2);
  }
  function soon() { if (!queued) { queued = true; requestAnimationFrame(update); } }
  body.addEventListener("scroll", soon, { passive: true });
  window.addEventListener("resize", soon);
  // details opening/closing and cards expanding change the content height
  if ("ResizeObserver" in window) new ResizeObserver(soon).observe(body.querySelector(".panel-content") || body);
  update();
})();

// Phones: the panel is a sheet the page scroll slides over the map. CSS scroll snap
// rests it at two places, peeking under the map or full (a strip of map left), so a
// flick keeps the OS's momentum. Tapping the grip goes to the other one.
(function () {
  var grip = document.getElementById("grip"), panel = document.querySelector(".panel");
  if (!grip || !panel) return;
  var phone = window.matchMedia("(max-width: 900px)");
  var still = window.matchMedia("(prefers-reduced-motion: reduce)");
  function fullY() {
    var pad = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
    return Math.max(0, panel.getBoundingClientRect().top + window.scrollY - pad);
  }
  function isFull() { return window.scrollY > fullY() / 2; }
  function go(y) { window.scrollTo({ top: y, behavior: still.matches ? "auto" : "smooth" }); }
  function label() {
    var full = isFull();
    grip.setAttribute("aria-expanded", full ? "true" : "false");
    grip.setAttribute("aria-label", full ? "Show more of the map" : "Show more of the panel");
  }
  window.wrSheet = {
    // pull the sheet up, unless it's already there or further
    full: function () { if (phone.matches && window.scrollY < fullY() - 1) go(fullY()); }
  };
  grip.addEventListener("click", function () { go(isFull() ? 0 : fullY()); });
  window.addEventListener("scroll", label, { passive: true });
  label();
})();

// Segmented controls: the sliding thumb measures the checked option, so options of
// different widths (the club start picker's "Your address") line up under it.
// Without JS the CSS falls back to equal-width stops.
(function () {
  function place(seg) {
    var r = seg.querySelector(".seg-opt input:checked");
    if (!r) return;
    var opt = r.closest(".seg-opt");
    // the thumb sits at left: 3px (the control's padding); offsetLeft includes it
    seg.style.setProperty("--thumb-x", (opt.offsetLeft - 3) + "px");
    seg.style.setProperty("--thumb-w", opt.offsetWidth + "px");
    seg.classList.add("measured");
  }
  document.querySelectorAll(".seg").forEach(function (seg) {
    place(seg);
    seg.addEventListener("change", function () { place(seg); });
    if (window.ResizeObserver) new ResizeObserver(function () { place(seg); }).observe(seg);
  });
})();
