import Button from '@cloudscape-design/components/button';
import { useLayoutContext } from '../../App';
import { heroButtonStyle } from '../../cloudscape-theme';
import { HeroSquircle } from '../../components/HeroSquircle';
import { highlightTerms } from '../../components/highlightTerms';
import { ExploreSection } from './ExploreSection';
import { GetStartedSection } from './GetStartedSection';
import { TrustedBySection } from './TrustedBySection';

export function HomePage() {
  const { theme } = useLayoutContext();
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
              Get started
            </Button>
            <Button
              fullWidth
              href="https://calendly.com/dstackai/discovery-call"
              target="_blank"
              iconName="external"
              iconAlign="right"
              style={heroButtonStyle}
            >
              Book a demo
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
