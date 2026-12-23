import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import {defineConfig} from 'vite';
import {readFileSync,writeFileSync} from 'node:fs';
export default defineConfig({
  base:'./',
  build:{cssCodeSplit:false,modulePreload:false,rollupOptions:{output:{format:'iife',inlineDynamicImports:true}}},
  plugins:[react(),tailwindcss(),{
    name:'classic-file-bundle',closeBundle(){
      const file='dist/index.html';
      writeFileSync(file,readFileSync(file,'utf8').replace('type="module" crossorigin','defer').replace(' crossorigin',''));
    }
  }]
});
