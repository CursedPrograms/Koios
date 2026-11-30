// Koios GitHub Pages: feature cards and the footer year.
(function () {
  'use strict';
  const features = [
  [
    "Your own GPU",
    "A local model through Ollama: nothing leaves your PC."
  ],
  [
    "Picks its model",
    "Finds your graphics card and takes the best model that fits; --qwen picks one."
  ],
  [
    "Asks first",
    "Every edit shown as a diff, every command before it runs."
  ],
  [
    "Shift+Tab modes",
    "Normal, accept edits, plan (changes nothing) and auto."
  ],
  [
    "Safeguards",
    "Broken edits refused, loops caught, context kept in bounds."
  ]
];
  const grid = document.getElementById('features');
  if (grid) {
    for (const [title, text] of features) {
      const card = document.createElement('article');
      const h = document.createElement('h2'); h.textContent = title;
      const p = document.createElement('p'); p.textContent = text;
      card.append(h, p); grid.appendChild(card);
    }
  }
  const year = document.getElementById('year');
  if (year) year.textContent = String(Math.max(2026, new Date().getFullYear()));
})();
