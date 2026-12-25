import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import {defineConfig} from 'vite';
export default defineConfig({base:'./',build:{rollupOptions:{input:{desktop:'index.html',phone:'phone.html'}}},plugins:[react(),tailwindcss()]});
