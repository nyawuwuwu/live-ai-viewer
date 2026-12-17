import { fileURLToPath, URL } from 'node:url'
import tailwindcss from '@tailwindcss/vite'
import { defineConfig } from 'vite'

export default defineConfig({
  base: '/ui/',
  plugins: [tailwindcss()],
  build: {
    outDir: fileURLToPath(new URL('../src/live_ai_viewer/web_dist', import.meta.url)),
    emptyOutDir: true,
    sourcemap: false,
  },
})
