/// <reference types="vitest/config" />
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { VitePWA } from 'vite-plugin-pwa'

export default defineConfig({
  plugins: [
    vue(),
    VitePWA({
      registerType: 'autoUpdate',
      includeAssets: ['favicon.svg'],
      manifest: {
        name: 'TG-SignPulse',
        short_name: 'TG-SignPulse',
        description: 'Telegram Automation Panel',
        // 与 index.html 首帧脚本的深色主题一致：深色启动屏避免安装后闪白；
        // 运行时标签栏颜色由 useTheme 动态同步 theme-color meta
        theme_color: '#0F171A',
        background_color: '#0F171A',
        lang: 'zh-CN',
        display: 'standalone',
        start_url: '/',
        icons: [
          {
            src: '/pwa-192x192.png',
            sizes: '192x192',
            type: 'image/png'
          },
          {
            src: '/pwa-512x512.png',
            sizes: '512x512',
            type: 'image/png'
          }
        ]
      },
      workbox: {
        globPatterns: ['**/*.{js,css,html,ico,png,svg}'],
        // 排除按需懒加载的备用语言包与重型编辑器/图表显式命名 chunk，避免首次打开后台过度预缓存
        globIgnores: [
          '**/assets/en-US-*.js',
          '**/assets/vendor-codemirror-*.js',
          '**/assets/vendor-mermaid-*.js',
        ],
        runtimeCaching: [
          {
            // 仅缓存常规 GET API；排除鉴权/SSE 流/运行时状态/配置/任务/插件/命中记录等
            // 敏感或动态数据，避免令牌过期后的旧响应、配置滞后与流式响应被缓存
            urlPattern: ({ url }) =>
              url.pathname.startsWith('/api/') &&
              !url.pathname.startsWith('/api/auth/') &&
              !url.pathname.startsWith('/api/events/') &&
              !url.pathname.startsWith('/api/ops/') &&
              !url.pathname.startsWith('/api/keyword-hits/') &&
              !url.pathname.startsWith('/api/accounts') &&
              !url.pathname.startsWith('/api/logs') &&
              !url.pathname.startsWith('/api/user/') &&
              !url.pathname.startsWith('/api/config/') &&
              !url.pathname.startsWith('/api/sign-tasks') &&
              !url.pathname.startsWith('/api/task-templates') &&
              !url.pathname.startsWith('/api/plugins') &&
              !url.pathname.startsWith('/api/semantic') &&
              !url.pathname.includes('/run'),
            handler: 'NetworkFirst',
            options: {
              cacheName: 'api-cache',
              expiration: { maxEntries: 50, maxAgeSeconds: 300 }
            }
          }
        ]
      }
    })
  ],
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('/node_modules/@codemirror/') || id.includes('/node_modules/@lezer/')) {
            return 'vendor-codemirror'
          }
          if (id.includes('/node_modules/mermaid/')) {
            return 'vendor-mermaid'
          }
          if (
            id.includes('/node_modules/vue/') ||
            id.includes('/node_modules/@vue/') ||
            id.includes('/node_modules/vue-router/') ||
            id.includes('/node_modules/pinia/') ||
            id.includes('/node_modules/vue-i18n/') ||
            id.includes('/node_modules/@intlify/') ||
            id.includes('/node_modules/@tanstack/')
          ) {
            return 'vendor-vue'
          }
        },
      },
    },
  },
  server: {
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8080',
        changeOrigin: true,
        ws: true,
      }
    }
  },
  test: {
    environment: 'jsdom',
    globals: true,
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
    setupFiles: ['src/test/setup.ts'],
    coverage: {
      provider: 'v8',
      include: [
        'src/lib/**/*.ts',
        'src/stores/**/*.ts',
        'src/composables/**/*.ts',
        'src/components/**/*.vue',
        'src/views/**/*.vue',
      ],
      exclude: ['src/test/**', 'src/**/*.d.ts'],
    },
  },
})
