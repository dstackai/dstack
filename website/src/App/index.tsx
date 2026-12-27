import { useEffect } from 'react';
import { Outlet, useLocation, useOutletContext } from 'react-router-dom';
import { CookieNotice } from '../components/CookieNotice';
import { SiteBanner } from '../components/SiteBanner';
import { SiteFooter } from '../components/SiteFooter';
import { SiteNavigation } from '../components/SiteNavigation';
import { ROUTES } from '../routes';
import { useTheme, ThemeMode } from '../theme';

export type LayoutContext = {
  theme: ThemeMode;
};

export function useLayoutContext() {
  return useOutletContext<LayoutContext>();
}

const pageMetadata: Record<string, { title: string; description: string; url: string; image: string }> = {
  [ROUTES.HOME]: {
    title: 'dstack — The open AI factory stack',
    description: 'dstack is an open-source orchestration layer for AI workloads on heterogeneous accelerators. It standardizes how data-center operators and cloud tenants manage compute, run training, and deploy serverless inference on GPU clouds, Kubernetes, VMs or bare-metal clusters.',
    url: 'https://dstack.ai/',
    image: 'https://dstack.ai/static-assets/static-assets/images/dstack-social.png',
  },
};

// Layout shell: persistent top navigation and footer wrapping the routed page.
export function App() {
  const { theme, toggleTheme } = useTheme();
  const { pathname } = useLocation();
  const metadata = pageMetadata[pathname.replace(/\/$/, '')] ?? pageMetadata[ROUTES.HOME];

  useEffect(() => {
    const { title, description, url, image } = metadata;
    document.title = title;
    document.querySelector('link[rel="canonical"]')?.setAttribute('href', url);
    document.querySelector('meta[property="og:url"]')?.setAttribute('content', url);
    for (const selector of ['meta[property="og:title"]', 'meta[name="twitter:title"]']) {
      document.querySelector(selector)?.setAttribute('content', title);
    }
    for (const selector of ['meta[name="description"]', 'meta[property="og:description"]', 'meta[name="twitter:description"]']) {
      document.querySelector(selector)?.setAttribute('content', description);
    }
    for (const selector of ['meta[property="og:image"]', 'meta[name="twitter:image"]']) {
      document.querySelector(selector)?.setAttribute('content', image);
    }
  }, [metadata]);

  const layoutContext: LayoutContext = { theme };

  return (
    <>
      <div className="site-header">
        <SiteBanner />
        <SiteNavigation theme={theme} onToggleTheme={toggleTheme} />
      </div>
      <Outlet context={layoutContext} />
      <SiteFooter theme={theme} onToggleTheme={toggleTheme} />
      <CookieNotice />
    </>
  );
}
