const config = {
  title: 'PROGNOS Docs',
  url: 'https://devanshshah-tech.github.io',
  baseUrl: '/Prognos/',
  trailingSlash: true,
  onBrokenLinks: 'throw',
  markdown: {
    hooks: { onBrokenMarkdownLinks: 'throw' },
  },
  presets: [
    ['classic', {
      docs: {
        path: 'docs',
        routeBasePath: '/',
        sidebarPath: './sidebars.mjs',
      },
      blog: false,
      theme: { customCss: './src/custom.css' },
    }],
  ],
  themeConfig: {
    colorMode: { respectPrefersColorScheme: true },
    navbar: {
      title: 'PROGNOS Docs',
      items: [
        { to: '/changelog/', label: 'Changelog', position: 'left' },
        { href: 'https://prognos.sureshots.in/', label: 'Open PROGNOS', position: 'right' },
        { href: 'https://github.com/devanshshah-tech/Prognos', label: 'GitHub', position: 'right' },
      ],
    },
    footer: {
      style: 'light',
      links: [
        {
          title: 'Helpline',
          items: [
            { label: 'Email: sureshotsnano@gmail.com', href: 'mailto:sureshotsnano@gmail.com' },
            { label: 'Call / SMS / WhatsApp: +918460667972', href: 'tel:+918460667972' },
          ],
        },
        {
          title: 'PROGNOS',
          items: [
            { label: 'Open PROGNOS', href: 'https://prognos.sureshots.in/' },
            { label: 'Changelog', to: '/changelog/' },
          ],
        },
      ],
    },
  },
};

export default config;
