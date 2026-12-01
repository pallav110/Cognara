import { createServer } from 'vite';

const server = await createServer({
  configFile: 'c:/Users/pallav/Desktop/Python/newpro/FRONTEND/dashboard/vite.config.js',
  root: 'c:/Users/pallav/Desktop/Python/newpro/FRONTEND/dashboard',
  server: {
    port: 30036,
    host: '0.0.0.0',
    allowedHosts: ['localhost', '127.0.0.1', 'spxbiai.devsparxit.com', 'spxbiai.uatsparxit.xyz'],
  },
});

await server.listen();
console.log('Frontend dev server running on http://localhost:30036');
