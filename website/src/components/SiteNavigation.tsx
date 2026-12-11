import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import Button from '@cloudscape-design/components/button';
import SideNavigation, { SideNavigationProps } from '@cloudscape-design/components/side-navigation';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { menuButtonStyle } from '../cloudscape-theme';
import { ThemeToggle } from './ThemeToggle';
import { asset } from '../asset';
import { BLOG_URL, DOCS_URL, ROUTES } from '../routes';
import { ThemeMode } from '../theme';

const skySignInUrl = 'https://sky.dstack.ai/';
const externalIconAriaLabel = 'External link icon';

// Primary links in the desktop top navigation (plain same-origin MkDocs links). The blog
// categories are listed individually (Benchmarks / Case studies / Blog) to mirror the docs
// header tabs — no "Resources" dropdown.
const audienceNavItems: Array<{ label: string; href: string }> = [
  { label: 'Docs', href: DOCS_URL },
  { label: 'Benchmarks', href: `${BLOG_URL}/benchmarks/` },
  { label: 'Case studies', href: `${BLOG_URL}/case-studies/` },
  { label: 'Blog', href: BLOG_URL },
];

// Items for the mobile slide-out navigation. The blog categories are top-level links (mirroring
// the flattened desktop nav), not a "Resources" section.
// "Sign in" (dstack Sky) comes before a primary "Book a demo"; the "Get started" section lists the
// products.
const signIn = { text: 'Sign in', href: skySignInUrl };
const bookDemo = { text: 'Book a demo', href: 'https://calendly.com/dstackai/discovery-call' };
const mobileNavigationItems: SideNavigationProps.Item[] = [
  { type: 'link', text: 'Docs', href: DOCS_URL },
  { type: 'link', text: 'Benchmarks', href: `${BLOG_URL}/benchmarks/` },
  { type: 'link', text: 'Case studies', href: `${BLOG_URL}/case-studies/` },
  { type: 'link', text: 'Blog', href: BLOG_URL },
  { type: 'link', ...signIn, external: true, externalIconAriaLabel },
  { type: 'link', ...bookDemo, external: true, externalIconAriaLabel },
];

export function SiteNavigation({
  theme,
  onToggleTheme,
}: {
  theme: ThemeMode;
  onToggleTheme: () => void;
}) {
  const navigate = useNavigate();
  const [mobileNavigationOpen, setMobileNavigationOpen] = useState(false);

  const go = (to: string) => {
    navigate(to);
    setMobileNavigationOpen(false);
  };

  return (
    <header className={`site-nav site-nav--home ${mobileNavigationOpen ? 'site-nav--mobile-open' : ''}`}>
      <div className="site-nav__inner">
        <div className="site-mobile-trigger">
          <Button
            variant="icon"
            iconName={mobileNavigationOpen ? 'close' : 'menu'}
            ariaLabel={mobileNavigationOpen ? 'Close navigation' : 'Open navigation'}
            ariaExpanded={mobileNavigationOpen}
            ariaControls="site-mobile-navigation"
            onClick={() => setMobileNavigationOpen(open => !open)}
          />
        </div>
        <button
          className="site-logo"
          aria-label="dstack home"
          onClick={() => go(ROUTES.HOME)}
        >
          <img src={asset('/static/logo-notext.svg')} alt="" />
          <span>dstack</span>
        </button>
        <nav className="site-menu" aria-label="Global">
          <SpaceBetween direction="horizontal" size="l" alignItems="center">
            {audienceNavItems.map(item => (
              <a key={item.label} className="site-menu-link" href={item.href}>
                {item.label}
              </a>
            ))}
            <ThemeToggle theme={theme} onToggle={onToggleTheme} className="theme-toggle--header" />
            <Button href={signIn.href} target="_blank" iconAlign="right" iconName="external" style={menuButtonStyle}>
              {signIn.text}
            </Button>
            <Button
              variant="primary"
              href={bookDemo.href}
              target="_blank"
              iconAlign="right"
              iconName="external"
              style={menuButtonStyle}
            >
              {bookDemo.text}
            </Button>
          </SpaceBetween>
        </nav>
        <div className="site-mobile-spacer" aria-hidden="true" />
      </div>
      {mobileNavigationOpen && (
        <div className="site-mobile-navigation" id="site-mobile-navigation">
          <SideNavigation items={mobileNavigationItems} onFollow={() => setMobileNavigationOpen(false)} />
        </div>
      )}
    </header>
  );
}
