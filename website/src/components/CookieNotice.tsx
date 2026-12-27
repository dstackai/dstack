import { useEffect, useState } from 'react';
import Button from '@cloudscape-design/components/button';
import Link from '@cloudscape-design/components/link';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { setAnalytics } from '../analytics';
import { menuButtonStyle } from '../cloudscape-theme';
import { PRIVACY_URL } from '../routes';

// The docs' notice (Material for MkDocs) saves its answer under the same key, so a visitor answers once
// for the whole site.
const CONSENT_KEY = '/.__consent';

export function CookieNotice() {
  const [open, setOpen] = useState(!localStorage.getItem(CONSENT_KEY));

  // The footer's "Cookie settings" opens it again through #__consent, as in the docs.
  useEffect(() => {
    const openFromHash = () => {
      if (location.hash === '#__consent') setOpen(true);
    };
    openFromHash();
    window.addEventListener('hashchange', openFromHash);
    return () => window.removeEventListener('hashchange', openFromHash);
  }, []);

  function answer(consent: { analytics?: boolean; github?: boolean }) {
    localStorage.setItem(CONSENT_KEY, JSON.stringify(consent));
    setAnalytics(!!consent.analytics);
    if (location.hash === '#__consent') location.hash = '';
    setOpen(false);
  }

  return (
    <section id="__consent" className="cookie-notice" aria-label="Cookies" hidden={!open}>
      <SpaceBetween size="m">
        <span>
          We use cookies to analyze traffic and improve your experience. Read our{' '}
          <Link href={PRIVACY_URL} fontSize="inherit">privacy policy</Link>.
        </span>
        <SpaceBetween direction="horizontal" size="xs">
          <Button variant="primary" style={menuButtonStyle} onClick={() => answer({ analytics: true, github: true })}>
            Accept all
          </Button>
          <Button style={menuButtonStyle} onClick={() => answer({})}>
            Reject all
          </Button>
        </SpaceBetween>
      </SpaceBetween>
    </section>
  );
}
