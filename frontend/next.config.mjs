/** @type {import('next').NextConfig} */
const API = (process.env.API_INTERNAL_URL || 'http://127.0.0.1:8000').replace(/\/$/, '');

const nextConfig = {
  output: 'standalone',
  reactStrictMode: true,
  poweredByHeader: false,
  // The browser only ever talks to this origin; the session cookie is HttpOnly and same-origin.
  async rewrites() {
    return [{ source: '/api/:path*', destination: `${API}/api/:path*` }];
  },
};

export default nextConfig;
