// Runtime API proxy. `rewrites()` in next.config.mjs is evaluated at build time, so on its own the
// `API_INTERNAL_URL` of a prebuilt (standalone / Docker) image could not be changed at start-up.
// This proxy reads the variable at request time and forwards /api/* to the backend.
import { NextRequest, NextResponse } from 'next/server';

export function proxy(req: NextRequest) {
  const base = (process.env.API_INTERNAL_URL || 'http://127.0.0.1:8000').replace(/\/$/, '');
  return NextResponse.rewrite(new URL(req.nextUrl.pathname + req.nextUrl.search, base));
}

export const config = { matcher: '/api/:path*' };
