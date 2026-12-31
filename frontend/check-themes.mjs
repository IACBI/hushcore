// Fails when a theme lacks a token or a colour pair used in style.css drops below WCAG 2.2 AA.
import { readFileSync } from 'node:fs';

const css = readFileSync(new URL('./themes.css', import.meta.url), 'utf8');

const TEXT = 4.5; // SC 1.4.3
const GRAPHIC = 3; // SC 1.4.11: control outlines, slider fills, meters
const PAIRS = [
    ...['text', 'text-soft', 'accent', 'accent-2', 'ok', 'warn', 'danger'].flatMap((colour) => [
        [colour, 'surface', TEXT],
        [colour, 'well', TEXT],
    ]),
    ['text', 'bg', TEXT],
    ['text-soft', 'bg', TEXT],
    ['ok', 'bg', TEXT],
    ['danger', 'bg', TEXT],
    ['on-accent', 'accent', TEXT],
    ['on-danger', 'danger', TEXT],
    ['control-line', 'surface', GRAPHIC],
    ['control-line', 'well', GRAPHIC],
];

function luminance(hex) {
    const [r, g, b] = [1, 3, 5].map((i) => {
        const c = parseInt(hex.slice(i, i + 2), 16) / 255;
        return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a, b) {
    const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return (hi + 0.05) / (lo + 0.05);
}

let failures = 0;
let themes = 0;
for (const [, name, body] of css.matchAll(/\[data-theme="([\w-]+)"\]\s*\{([^}]*)\}/g)) {
    themes += 1;
    const tokens = Object.fromEntries([...body.matchAll(/--([\w-]+):\s*(#[0-9a-f]{6});/g)].map((m) => [m[1], m[2]]));
    let lowest = Infinity;
    for (const [fg, bg, minimum] of PAIRS) {
        if (!tokens[fg] || !tokens[bg]) {
            console.error(`${name}: missing --${tokens[fg] ? bg : fg}`);
            failures += 1;
            continue;
        }
        const ratio = contrast(tokens[fg], tokens[bg]);
        if (minimum === TEXT) lowest = Math.min(lowest, ratio);
        if (ratio < minimum) {
            console.error(`${name}: --${fg} on --${bg} is ${ratio.toFixed(2)}:1, needs ${minimum}:1`);
            failures += 1;
        }
    }
    console.log(`${name}: lowest text contrast ${lowest.toFixed(2)}:1`);
}

if (!themes) {
    console.error('No themes found in themes.css');
    failures += 1;
}
process.exitCode = failures ? 1 : 0;
