"use strict";

document.addEventListener("DOMContentLoaded", () => {
  if (typeof renderMathInElement === "function") {
    renderMathInElement(document.querySelector(".summary"), {
      delimiters: [
        { left: "$$", right: "$$", display: true },
        { left: "\\[", right: "\\]", display: true },
        { left: "\\(", right: "\\)", display: false },
        { left: "$", right: "$", display: false },
      ],
      throwOnError: false,
      ignoredTags: ["script", "noscript", "style", "textarea", "pre", "code"],
    });
  }

  const body = document.body;
  const storedTheme = localStorage.getItem("prism-reader-theme") || "light";
  const storedSize = localStorage.getItem("prism-reader-size") || "standard";
  const storedWidth = localStorage.getItem("prism-reader-width") || "standard";
  body.dataset.theme = storedTheme;
  body.dataset.size = storedSize;
  body.dataset.width = storedWidth;

  document.querySelectorAll("button[data-theme]").forEach((button) => {
    button.classList.toggle("selected", button.dataset.theme === storedTheme);
    button.addEventListener("click", () => {
      body.dataset.theme = button.dataset.theme;
      localStorage.setItem("prism-reader-theme", button.dataset.theme);
      document.querySelectorAll("button[data-theme]").forEach((option) => {
        option.classList.toggle("selected", option === button);
      });
    });
  });

  document.querySelectorAll("button[data-size]").forEach((button) => {
    button.classList.toggle("selected", button.dataset.size === storedSize);
    button.addEventListener("click", () => {
      body.dataset.size = button.dataset.size;
      localStorage.setItem("prism-reader-size", button.dataset.size);
      document.querySelectorAll("button[data-size]").forEach((option) => {
        option.classList.toggle("selected", option === button);
      });
    });
  });

  const widthToggle = document.getElementById("width-toggle");
  if (widthToggle) {
    const wide = storedWidth === "wide";
    widthToggle.setAttribute("aria-pressed", String(wide));
    widthToggle.querySelector("span").textContent = wide ? "Standard" : "Wide";
    widthToggle.addEventListener("click", () => {
      const nextWidth = body.dataset.width === "wide" ? "standard" : "wide";
      body.dataset.width = nextWidth;
      localStorage.setItem("prism-reader-width", nextWidth);
      const isWide = nextWidth === "wide";
      widthToggle.setAttribute("aria-pressed", String(isWide));
      widthToggle.querySelector("span").textContent = isWide ? "Standard" : "Wide";
    });
  }
});
