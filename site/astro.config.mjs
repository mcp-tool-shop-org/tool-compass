// @ts-check
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import tailwindcss from '@tailwindcss/vite';

/**
 * Recursively locate <pre> elements in an Expressive Code HAST node and make
 * them keyboard-focusable scrollable regions (SC 2.1.1).
 * @param {any} node
 * @param {string} label
 */
function markPreFocusable(node, label) {
  if (!node || typeof node !== 'object') return;
  if (node.type === 'element' && node.tagName === 'pre') {
    node.properties = node.properties ?? {};
    node.properties.tabIndex = 0;
    node.properties.role = 'region';
    node.properties['aria-label'] = label;
  }
  if (Array.isArray(node.children)) {
    for (const child of node.children) markPreFocusable(child, label);
  }
}

const focusableCodeBlocksPlugin = {
  name: 'focusable-code-blocks',
  hooks: {
    postprocessRenderedBlock({ codeBlock, renderData }) {
      const title = codeBlock?.title;
      const lang = codeBlock?.language;
      const label = title ? `Code block: ${title}` : lang ? `Code block: ${lang}` : 'Code block';
      markPreFocusable(renderData.blockAst, label);
    },
  },
};

// https://astro.build/config
export default defineConfig({
  site: 'https://mcp-tool-shop-org.github.io',
  base: '/tool-compass',
  integrations: [
    starlight({
      title: 'Tool Compass',
      description: 'Tool Compass handbook',
      social: [
        { icon: 'github', label: 'GitHub', href: 'https://github.com/mcp-tool-shop-org/tool-compass' },
      ],
      components: {
        Search: './src/components/Search.astro',
        MarkdownContent: './src/components/MarkdownContent.astro',
      },
      expressiveCode: {
        plugins: [focusableCodeBlocksPlugin],
      },
      sidebar: [
        // Diátaxis-aligned grouping (https://diataxis.fr/). Order: tutorials
        // (learn) → how-to (do) → reference (look up) → explanation (understand).
        {
          label: 'Overview',
          items: [
            { label: 'Handbook', slug: 'handbook' },
          ],
        },
        {
          label: 'Tutorials',
          items: [
            { label: 'Beginners', slug: 'handbook/beginners' },
            { label: 'Getting Started', slug: 'handbook/getting-started' },
          ],
        },
        {
          label: 'How-To Guides',
          items: [
            { label: 'Operations', slug: 'handbook/operations' },
          ],
        },
        {
          label: 'Reference',
          items: [
            { label: 'Tools', slug: 'handbook/tools' },
            { label: 'Configuration', slug: 'handbook/configuration' },
          ],
        },
        {
          label: 'Explanation',
          items: [
            { label: 'Architecture', slug: 'handbook/architecture' },
          ],
        },
      ],
      customCss: ['./src/styles/starlight-custom.css'],
      disable404Route: true,
    }),
  ],
  vite: {
    plugins: [tailwindcss()],
  },
});
