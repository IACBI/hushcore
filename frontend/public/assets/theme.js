/* Applies the saved theme before the first paint; app.js handles the picker.
   A classic script on purpose: modules run only after the page has been laid out. */
(function () {
    'use strict';
    const THEMES = ['midnight', 'console', 'velvet', 'daylight', 'contrast'];
    const light = window.matchMedia('(prefers-color-scheme: light)');

    function saved() {
        try {
            return localStorage.getItem('hushcore.theme');
        } catch {
            return null;
        }
    }

    function choice() {
        const name = saved();
        return THEMES.includes(name) ? name : 'system';
    }

    function apply(name = choice()) {
        document.documentElement.dataset.theme = name === 'system' ? (light.matches ? 'daylight' : 'midnight') : name;
    }

    window.HushCoreTheme = {
        choice,
        apply,
        save(name) {
            try {
                localStorage.setItem('hushcore.theme', name);
            } catch {
                // Private windows may refuse storage; the theme then lasts until the page closes.
            }
        },
    };
    apply();
})();
