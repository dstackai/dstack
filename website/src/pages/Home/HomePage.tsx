import { useEffect } from 'react';
import Button from '@cloudscape-design/components/button';
import { track } from '../../analytics';
import { useLayoutContext } from '../../App';
import { heroButtonStyle } from '../../cloudscape-theme';
import { HeroSquircle } from '../../components/HeroSquircle';
import { highlightTerms } from '../../components/highlightTerms';
import { ArrowIcon } from '../../components/ViewDocsButton';
import { DOCS_URL } from '../../routes';
import { ExploreSection } from './ExploreSection';
import { GetStartedSection } from './GetStartedSection';
import { TrustedBySection } from './TrustedBySection';

export function HomePage() {
  const { theme } = useLayoutContext();

  // section_view, once per section, when its heading first comes into view.
  useEffect(() => {
    const observer = new IntersectionObserver(
      entries => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          track('section_view', { section: (entry.target as HTMLElement).innerText.replace(/\s+/g, ' ') });
          observer.unobserve(entry.target);
        }
      },
      { threshold: 0.5 },
    );
    document.querySelectorAll('.home-stack h2').forEach(heading => observer.observe(heading));
    return () => observer.disconnect();
  }, []);

  return (
    <main className="home-main">
      <section className="home-hero">
        <div className="home-hero__art" aria-hidden="true">
          <div className="site-frame home-hero__art-frame">
            <HeroSquircle theme={theme} />
          </div>
        </div>
        <div className="site-frame home-hero__content">
          <h2>The open AI factory stack</h2>
          <p>
            {highlightTerms(
              'dstack is an open-source orchestration layer for AI workloads on heterogeneous accelerators. ' +
              'It standardizes how data-center operators and cloud tenants manage compute, run training, and deploy ' +
              'serverless inference on GPU clouds, Kubernetes, VMs or bare-metal clusters.',
            )}
          </p>
          <div className="home-hero__actions cta-pair">
            <Button
              variant="primary"
              fullWidth
              href="#resources"
              onClick={event => {
                event.preventDefault();
                document.getElementById('resources')?.scrollIntoView({ behavior: 'smooth' });
              }}
              style={heroButtonStyle}
            >
              <span className="cta-with-arrow__label">
                Get started
                <ArrowIcon />
              </span>
            </Button>
            <Button fullWidth href={DOCS_URL} style={heroButtonStyle}>
              View docs
            </Button>
          </div>
        </div>
      </section>

      <div className="site-frame home-stack home-no-rail">
        <div className="docs-body docs-body--no-rail">
          <article className="docs-article">
            <ExploreSection />
            {/* TODO: The FAQ is hidden until it's reworked for the AI factory stack. To show it again, import
                FaqSection from './FaqSection' and render <FaqSection imageFirst /> here. */}
            <TrustedBySection />
            <GetStartedSection />
          </article>
        </div>
      </div>
    </main>
  );
}
