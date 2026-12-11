import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { expect, it } from 'vitest';

/**
 * The page loads its fonts, styles, scripts and images from the platform that serves it. The fonts used
 * to come from Google's servers, so every user's browser called Google.
 */
it('the console loads no font, style, script or image from another host', () => {
    const src = join(__dirname, '..');
    const files = (readdirSync(src, { recursive: true }) as string[])
        .filter(file => /\.(tsx?|css)$/.test(file) && !/\.test\.tsx?$/.test(file));
    expect(files.length).toBeGreaterThan(100);

    const loads = /<(?:link|script|img|iframe)\b[^>]*?\b(?:href|src)=\{?["'`](?:https?:)?\/\/[^"'`]+|(?:url\(|@import)\s*["']?(?:https?:)?\/\/[^"')]+/g;
    const outside = files.flatMap(file =>
        (readFileSync(join(src, file), 'utf8').match(loads) ?? []).map(found => `${file}: ${found.replace(/\s+/g, ' ')}`));
    expect(outside).toEqual([]);
});
