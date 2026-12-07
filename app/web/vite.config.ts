import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

// 开发时用 5173（代理到 7712 的后端），构建产物由 FastAPI 静态托管。
export default defineConfig({
  plugins: [react(), tailwindcss()],
  base: '/',
  // Prefer authored TypeScript over stale adjacent JavaScript build artifacts.
  resolve: { extensions: ['.mjs', '.mts', '.ts', '.tsx', '.js', '.jsx', '.json'] },
  server: {
    port: 5173,
    proxy: { '/api': 'http://127.0.0.1:7712', '/plugins': 'http://127.0.0.1:7712' },
  },
  build: {
    outDir: 'dist',
    // Existing desktop pages can still request a previous hashed entry.
    emptyOutDir: false,
    chunkSizeWarningLimit: 1200,
  },
});
