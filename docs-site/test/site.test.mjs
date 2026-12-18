import assert from 'node:assert/strict';
import { readFile, readdir, stat } from 'node:fs/promises';
import { test } from 'node:test';

import config from '../astro.config.mjs';

// Read where the site is published from the same config, and environment, the build used.
const origin = new URL(config.site).origin;
const base = config.base.endsWith('/') ? config.base : `${config.base}/`;
const dist = new URL('../dist/', import.meta.url);
const pages = [
  '',
  'start/overview/',
  'start/install/',
  'start/connect/',
  'start/replay/',
  'examples/livekit-agent/',
  'examples/docker/',
  'examples/terminal-recording/',
  'guides/python-integration/',
  'guides/troubleshooting/',
  'guides/ask-across-calls/',
  'guides/read-a-call/',
  'guides/label-and-measure/',
  'guides/connect-an-assistant/',
  'reference/analysis/',
  'reference/settings/',
  'reference/data-and-privacy/',
  'reference/livekit-capture/',
  'reference/pipecat/',
];

const getPage = (route) => readFile(new URL(`${route}index.html`, dist), 'utf8');

test('the full site is generated under the Pages project path', async () => {
  for (const route of pages) {
    const html = await getPage(route);
    assert.ok(html.includes(`href="${origin}${base}${route}"`), `canonical URL for ${route}`);
    assert.match(html, /<h1[\s>]/);
  }
  await stat(new URL('pagefind/pagefind.js', dist));
  const root = await readdir(dist);
  assert.ok(!root.some((entry) => /^(?:\.|private$|archive$|console-recordings$)/.test(entry)));
});

test('former analysis guides and first replay lead to the slow-reply recipe', async () => {
  const recipe = 'guides/ask-across-calls/#find-and-cite-a-slow-reply';
  for (const route of ['guides/analyze-reply-times/', 'guides/analyze-saved-sessions/']) {
    const html = await getPage(route);
    const refresh = html.match(/<meta http-equiv="refresh" content="0;\s*url=([^"]+)"/i);
    assert.ok(refresh, `static redirect for ${route}`);
    assert.equal(new URL(refresh[1], `${origin}${base}${route}`).href, `${origin}${base}${recipe}`);
  }
  assert.match(await getPage('guides/ask-across-calls/'), /id="find-and-cite-a-slow-reply"/);
  assert.match(await getPage('start/replay/'), /href="[^"]*guides\/ask-across-calls\/#find-and-cite-a-slow-reply"/);
});

test('the previous Python install URL redirects to the quickstart alternative', async () => {
  const html = await getPage('guides/python-install/');
  const refresh = html.match(/<meta http-equiv="refresh" content="0;\s*url=([^"]+)"/i);
  assert.ok(refresh, 'static redirect for the old install guide');
  assert.equal(refresh[1], `${base}start/install/#without-docker`);
});

test('both LLM index spellings publish the same text and link to built docs', async () => {
  const indexUrl = new URL(`${base}llms.txt`, origin);
  const index = await readFile(new URL('llms.txt', dist), 'utf8');
  assert.match(index, /^# Finchvox\r?\n\r?\n> /);
  assert.equal(await readFile(new URL('llm.txt', dist), 'utf8'), index);
  const links = [...index.matchAll(/^- \[[^\]]+\]\(([^)]+)\)/gm)];
  assert.ok(links.length > 0, 'curated docs links');
  for (const [, href] of links) {
    const url = new URL(href, indexUrl);
    assert.equal(url.origin, origin, href);
    assert.ok(url.pathname.startsWith(base), `${href} escapes the Pages base`);
    const html = await getPage(url.pathname.slice(base.length));
    assert.ok(html.includes(`rel="describedby" href="${base}llms.txt"`), `index discovery link on ${href}`);
  }
});

test('the quickstart has linear next-page navigation', async () => {
  const steps = pages.slice(1, 5);
  for (const [index, route] of steps.slice(0, -1).entries()) {
    const html = await getPage(route);
    assert.ok(html.includes(`href="${base}${steps[index + 1]}" rel="next"`), `next page for ${route}`);
  }
  assert.doesNotMatch(await getPage('start/replay/'), /rel="next"/);
  assert.doesNotMatch(await getPage('guides/troubleshooting/'), /rel="(?:prev|next)"/);
});

test('the quickstart leads with Docker and offers a Python alternative on the same page', async () => {
  const install = await getPage('start/install/');
  assert.ok(install.includes('id="without-docker"'));
  const [docker, python] = install.split('id="without-docker"').map((chunk) => chunk.replace(/<[^>]*>/g, ''));
  assert.ok(docker.includes('docker pull ghcr.io/abdo-eid/finchvox:main'));
  assert.ok(docker.includes('docker run'));
  assert.match(docker, /127\.0\.0\.1:3000:3000/);
  assert.match(docker, /finchvox-data:\/data/);
  assert.doesNotMatch(docker, /uv tool install|4317:4317/);
  assert.match(python, /uv tool install/);
  assert.match(await getPage('start/connect/'), /LIVEKIT_OBSERVABILITY_URL/);
});

test('the site covers LiveKit uploads and Docker operations beyond the quickstart', async () => {
  const connect = await getPage('start/connect/');
  assert.match(connect, /href="[^"]*reference\/livekit-capture\/#redirected-sdk-uploads"/);
  const capture = await getPage('reference/livekit-capture/');
  for (const detail of [
    '/observability/recordings/v0',
    'id="how-recordings-match-calls"',
    'id="python-exporter-and-session-uploads"',
    'id="what-finchvox-shows"',
  ]) {
    assert.ok(capture.includes(detail), detail);
  }

  const docker = await getPage('examples/docker/');
  for (const detail of [
    'FINCHVOX_SERVER__MAX_IMPORT_MB',
    'FINCHVOX_INSTALL_FFMPEG',
    'id="notes-for-windows"',
    'id="back-up-or-move-sessions"',
  ]) {
    assert.ok(docker.includes(detail), detail);
  }
});

test('the homepage has one main button, linking to the quickstart', async () => {
  const home = await getPage('');
  const setupLink = `href="${base}start/overview/"`;
  assert.equal(home.match(/class="sl-link-button not-content primary\b/g)?.length, 1, 'one main button');
  assert.equal(home.split(setupLink).length - 1, 1, 'one link to the quickstart');
  assert.match(home, new RegExp(`${setupLink}[^>]*>Start here`));
  assert.ok(!home.includes('Analyze saved sessions'), 'no separate analysis action on the homepage');
  assert.ok(!home.includes('Pick your starting point'), 'no second choice section');
  assert.ok(!home.includes(`href="${base}examples/docker/"`), 'no separate Docker entry on the homepage');
});

test('the homepage preserves the original bird and shows three linked app screenshots', async () => {
  const home = await getPage('');
  const hero = home.match(/<section class="home-hero"[\s\S]*?<\/section>/)?.[0];
  assert.ok(hero, 'homepage hero section');
  assert.match(hero, /<img\b[^>]*src="[^"]*finchvox-logo[^"]*"/);
  assert.match(hero, /<h1 id="_top"[^>]*>Debug voice agents<\/h1>/);
  for (const view of ['sessions', 'transcript', 'trace']) {
    assert.match(hero, new RegExp(`<a\\b[^>]*href="[^"]*livekit-insights-${view}[^"]*\\.png"`));
    assert.match(hero, new RegExp(`<img\\b[^>]*src="[^"]*livekit-insights-${view}[^"]*"`));
  }
  assert.match(hero, /Finchvox screenshots from synthetic calls/);
  assert.doesNotMatch(hero, /data-replay-preview/);
  assert.match(await getPage('start/replay/'), /data-replay-preview/);
  const siteTitle = home.match(/<a\b[^>]*class="site-title\b[^"]*"[^>]*>[\s\S]*?<\/a>/)?.[0];
  assert.match(siteTitle ?? '', /<img\b[^>]*src="[^"]*finchvox-logo[^"]*"/);
});

test('internal links, anchors, and generated assets resolve under the project path', async () => {
  for (const route of pages) {
    const html = await getPage(route);
    const here = new URL(`${base}${route}`, origin);
    for (const [, raw] of html.matchAll(/\s(?:href|src)="([^"]+)"/g)) {
      const url = new URL(raw.replaceAll('&amp;', '&'), here);
      if (url.origin !== origin) continue;
      assert.ok(url.pathname.startsWith(base), `${route}: ${raw} escapes the Pages base`);
      const target = url.pathname.slice(base.length);
      if (!/\.[a-z\d]+$/i.test(target)) {
        const page = target && !target.endsWith('/') ? `${target}/` : target;
        const linked = await getPage(page);
        if (url.hash.length > 1) {
          const id = decodeURIComponent(url.hash.slice(1));
          assert.ok(linked.includes(`id="${id}"`), `${route}: missing anchor ${raw}`);
        }
      } else {
        await stat(new URL(target, dist));
      }
    }
  }
});
