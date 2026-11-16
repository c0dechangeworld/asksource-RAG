import path from 'node:path'
import { fileURLToPath } from 'node:url'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

const __dirname = path.dirname(fileURLToPath(import.meta.url))

// https://vite.dev/config/
export default defineConfig({
  plugins: [tailwindcss(), react()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    proxy: {
      // 联调：按“服务名”分流到不同微服务（版本在路径里，路由只看服务段，加新服务复制一行）
      // 匹配规则：前缀匹配，更具体的 key 放前面
      '/api/auth': {
        target: 'http://127.0.0.1:8000', // auth 服务
        changeOrigin: true,
      },
      '/api/kb': {
        target: 'http://127.0.0.1:8000', // kb 知识库（暂与 auth 同应内，chunk 微服务上线后再拆）
        changeOrigin: true,
      },
      // '/api/chunk': {
      //   target: 'http://127.0.0.1:8001', // chunk 服务（待上线）
      //   changeOrigin: true,
      // },
    },
  },
})
