import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';

// The Pages workflow passes where the site is deployed (configure-pages' origin and
// base_path, which is "" on a custom domain). Other builds use the project page.
// The base is set here, not with `astro build --base`, because the redirects and
// the head link below are plain strings that Astro doesn't rewrite.
const site = process.env.DOCS_SITE || 'https://abdo-eid.github.io';
const base = process.env.DOCS_SITE ? (process.env.DOCS_BASE ?? '') : '/finchvox';
const replyRecipe = `${base}/guides/ask-across-calls/#find-and-cite-a-slow-reply`;

export default defineConfig({
  site,
  base: base || '/',
  trailingSlash: 'always',
  redirects: {
    '/guides/analyze-reply-times': replyRecipe,
    '/guides/analyze-saved-sessions': replyRecipe,
    '/guides/python-install': `${base}/start/install/#without-docker`,
  },
  integrations: [
    starlight({
      title: 'Finchvox Docs',
      description: 'Open-source observability for LiveKit voice agents: replay any call, ask questions across calls, and let your coding assistant investigate.',
      disable404Route: true,
      logo: { src: '../ui/images/finchvox-logo.png' },
      favicon: '/favicon.svg',
      pagination: false,
      head: [{ tag: 'link', attrs: { rel: 'describedby', href: `${base}/llms.txt` } }],
      social: [{ icon: 'github', label: 'GitHub', href: 'https://github.com/Abdo-Eid/finchvox' }],
      customCss: ['./src/styles/finchvox.css'],
      components: { Hero: './src/components/HomeHero.astro' },
      sidebar: [
        {
          label: 'Get started',
          items: ['start/overview', 'start/install', 'start/connect', 'start/replay'],
        },
        {
          label: 'Ask across calls',
          items: ['guides/ask-across-calls', 'guides/read-a-call', 'guides/label-and-measure'],
        },
        'guides/connect-an-assistant',
        {
          label: 'Setup & troubleshooting',
          items: ['guides/python-integration', 'examples/docker', 'guides/troubleshooting'],
        },
        {
          label: 'Examples',
          items: ['examples/livekit-agent', 'examples/terminal-recording'],
        },
        {
          label: 'Reference',
          items: ['reference/analysis', 'reference/livekit-capture', 'reference/settings', 'reference/data-and-privacy', 'reference/pipecat'],
        },
      ],
    }),
  ],
});
