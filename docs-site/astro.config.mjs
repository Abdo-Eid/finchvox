import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';

const base = '/finchvox';
const replyRecipe = `${base}/reference/analysis/#find-and-cite-a-slow-reply`;

export default defineConfig({
  site: 'https://abdo-eid.github.io',
  base,
  trailingSlash: 'always',
  redirects: {
    '/guides/analyze-reply-times': replyRecipe,
    '/guides/analyze-saved-sessions': replyRecipe,
    '/guides/python-install': `${base}/start/install/#without-docker`,
  },
  integrations: [
    starlight({
      title: 'Finchvox Docs',
      description: 'Replay and debug LiveKit agent sessions on your own machine.',
      disable404Route: true,
      logo: { src: '../ui/images/finchvox-logo.png' },
      favicon: '/favicon.svg',
      pagination: false,
      head: [{ tag: 'link', attrs: { rel: 'describedby', href: `${base}/llms.txt` } }],
      social: [{ icon: 'github', label: 'GitHub', href: 'https://github.com/Abdo-Eid/finchvox' }],
      editLink: { baseUrl: 'https://github.com/Abdo-Eid/finchvox/edit/main/docs-site/' },
      customCss: ['./src/styles/finchvox.css'],
      components: { Hero: './src/components/HomeHero.astro' },
      sidebar: [
        {
          label: 'Get started',
          items: ['start/overview', 'start/install', 'start/connect', 'start/replay'],
        },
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
