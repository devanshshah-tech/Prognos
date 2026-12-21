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
  },
};

export default config;
