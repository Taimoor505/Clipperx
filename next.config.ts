import type { NextConfig } from 'next';

// CLIPPERX_DESKTOP=1 builds plain static files that the desktop app serves itself
const isDesktop = process.env.CLIPPERX_DESKTOP === '1';

const nextConfig: NextConfig = {
  reactStrictMode: true,
  // Lint and type errors fail the build (run `npm run lint` / `npm run typecheck` locally)
  eslint: { ignoreDuringBuilds: false, dirs: ['app', 'components', 'lib'] },
  typescript: { ignoreBuildErrors: false },
  images: { unoptimized: isDesktop },
  output: isDesktop ? 'export' : 'standalone',
  // Separate build folder, so a desktop build can run while `next dev` is up
  distDir: isDesktop ? '.next-desktop' : '.next',
  transpilePackages: ['motion'],
};

export default nextConfig;
