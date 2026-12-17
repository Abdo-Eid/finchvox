# Finchvox Docs

A static Astro Starlight site. It is built independently of the Python app and the UI in `../ui/`. Pages never connect to a local Finchvox server or include real session data.

User-facing setup, operations, and reference guides live here. The repository's [`docs/`](../docs/) keeps [contributor instructions](../docs/DEVELOPMENT.md), architecture, developer notes, and the root README screenshots.

## Work on the site

Use Node.js 24 LTS and npm. From this directory:

```sh
npm ci
npm run dev
```

Open `http://localhost:4321/finchvox/`. Write guides under `src/content/docs/` as Markdown; use MDX (Markdown with components) for snippets and the replay illustration. `astro.config.mjs` defines the sidebar order. The quickstart opts into Previous and Next. Use relative links between Markdown pages and `import.meta.env.BASE_URL` in components so links work under the GitHub Pages project path.

Use the existing runnable examples as the source of truth, and use only synthetic data for public demos and screenshots. The LiveKit example page pulls in `examples/livekit/agent.py` at build time rather than maintaining a duplicate snippet.

Maintain the public docs index for AI agents in [`src/llms.ts`](src/llms.ts), with links relative to the docs root (`start/install/`). The build turns them into full URLs from `site` and `base` and serves the same text as `llms.txt` and, for the alternate spelling, `llm.txt`. Every page links to `llms.txt` in its head.

The homepage shares the three synthetic screenshots in [`src/assets/`](src/assets/) with the root README. **Start here** opens the LiveKit quickstart. The interactive walkthrough is under **Replay your first call**, which also links to the slow-reply recipe in the analysis reference. The docs header and hero reuse the bird from `../ui/images/finchvox-logo.png`.

## Check and preview the build

```sh
npm test
npm run preview
```

The test builds `dist/` and checks generated pages, the quickstart's Next links, internal URLs and anchors, and the search index. Test the real search using the production preview, not the dev server.

## Publish on GitHub Pages

In `Abdo-Eid/finchvox`, select **Settings → Pages → Build and deployment → Source → GitHub Actions**. The [docs workflow](../.github/workflows/docs.yml) builds pull requests that touch the site or its example source. It publishes only from `main` on `Abdo-Eid/finchvox`, on relevant pushes or a manual run. The site is at `https://abdo-eid.github.io/finchvox/`.

Before advertising the docs URL, follow the [image publishing checklist](../docs/DEVELOPMENT.md#publish-the-docker-image).

The workflow reads where Pages publishes the site with `actions/configure-pages` and passes it to the build as `DOCS_SITE` and `DOCS_BASE`, so a renamed repository or a custom domain needs no change to the site, its `llms.txt` links or the tests, which read the same config. Builds without those variables, such as local builds and pull requests, use the project page. Only the deployment guard names the repository, on purpose: update `github.repository` in the workflow when the repository moves. To build for another address locally, set both variables:

```sh
DOCS_SITE=https://docs.example.com DOCS_BASE= npm test
```
