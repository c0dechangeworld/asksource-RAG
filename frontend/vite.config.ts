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
        target: 'http://127.0.0.1:8000', // kb 知识库（摄取只触发不代跑，仍在 api 上）
        changeOrigin: true,
      },
      // 不要为 chunk(8001) / vector(8002) 加代理：那两个是内部服务，只接受带
      // X-Internal-Token 的服务间调用，也没开 CORS。浏览器能碰到它们就是配置写错了：
      // 前端永远只跟 api 说话，摄取进度靠文档 status 轮询（见 routes/knowledge.py）。
    },
  },
})
