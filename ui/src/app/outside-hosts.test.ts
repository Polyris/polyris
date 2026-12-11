import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { expect, it } from 'vitest';

/**
 * Every other host the source names, by file. The page loads its fonts, styles, scripts and images from the
 * platform that serves it: the fonts used to come from Google's servers, so every user's browser called Google.
 * Add a host here only if the page does not load anything from it by itself.
 */
const NAMED: Record<string, string[]> = {
    'app/layout.tsx': ['http://localhost:3000'], // the base of the page's metadata in a build without a site URL
    'components/HelpModal.tsx': ['https://abc123.execute-api.us-east-1.amazonaws.com', 'https://{api-id}.execute-api.us-east-1.amazonaws.com'], // examples to read
    'utils/formatters.ts': ['https://${region}.console.aws.amazon.com'], // links that the user opens
};

it('the console names no other host that it could load something from', () => {
    const src = join(__dirname, '..');
    const files = (readdirSync(src, { recursive: true }) as string[])
        .filter(file => /\.(tsx?|css)$/.test(file) && !/\.test\.tsx?$/.test(file));
    expect(files.length).toBeGreaterThan(100);

    // With a scheme, or without one after a quote or a bracket ("//cdn.example.com"); a comment's slashes are neither
    const host = /https?:\/\/[^\s/"'`)]+|(?<=["'`(])\/\/[\w-]+(?:\.[\w-]+)+/g;
    const named = files.flatMap(file => {
        const hosts = readFileSync(join(src, file), 'utf8').match(host);
        return hosts ? [[file, [...new Set(hosts)]]] : [];
    });
    expect(Object.fromEntries(named)).toEqual(NAMED);
});
