import { Fragment, Ref, useEffect, useId, useRef, useState } from 'react';
import CodeView from '@cloudscape-design/code-view/code-view';
import shHighlight from '@cloudscape-design/code-view/highlight/sh';
import Button, { ButtonProps } from '@cloudscape-design/components/button';
import { track } from '../../analytics';
import { mainButtonStyle } from '../../cloudscape-theme';
import { CloudGlyph, GithubGlyph, LayersGlyph } from '../../components/Capabilities';
import { ContentTabs } from '../../components/ContentTabs';
import { ViewDocsButton } from '../../components/ViewDocsButton';
import { highlightTerms } from '../../components/highlightTerms';
import { installMethods, maxInstallLines, padYamlToLines } from '../../data/snippets';
import { DOCS_URL, docsUrl } from '../../routes';
import { FactoryGetStartedBox } from './FactoryGetStartedBox';
import { SkyGetStartedBox } from './SkyGetStartedBox';
import { WhitepaperForm } from './WhitepaperForm';

// The docs' product menu (`extra.products` in mkdocs.yml) uses a shorter dstack description.
const products = [
  {
    id: 'dstack',
    name: 'dstack',
    description: 'A unified orchestration interface across GPU clouds, Kubernetes, VMs, and bare-metal clusters.',
    group: 'Self-hosted',
    icon: <GithubGlyph />,
  },
  {
    id: 'factory',
    name: 'dstack Factory',
    description: 'A multi-tenant orchestration stack for AI labs, data centers, and AI token factories.',
    group: 'Self-hosted',
    icon: <LayersGlyph />,
  },
  {
    id: 'sky',
    name: 'dstack Sky',
    description: 'Unified access to GPU clouds. Better prices and one billing.',
    group: 'Hosted by us',
    icon: <CloudGlyph />,
  },
] as const;

type ProductId = (typeof products)[number]['id'];

export function GetStartedSection() {
  const [product, setProduct] = useState<ProductId>('dstack');
  // dstack Factory's "Whitepaper" button turns its box into a form; Cancel or Download turn it back.
  const [whitepaper, setWhitepaper] = useState(false);
  const whitepaperButton = useRef<ButtonProps.Ref>(null);
  const detail = useRef<HTMLDivElement>(null);
  const id = useId();
  const footer = (
    <ProductFooter
      product={product}
      onWhitepaper={() => {
        setWhitepaper(true);
        track('whitepaper_form_open');
      }}
      whitepaperButton={whitepaperButton}
    />
  );
  const closeWhitepaper = () => {
    setWhitepaper(false);
    requestAnimationFrame(() => whitepaperButton.current?.focus());
  };

  // "/#whitepaper" (the dstack Factory docs link to it) opens dstack Factory's whitepaper form.
  const openedFromLink = useRef(false);
  useEffect(() => {
    const openFromHash = () => {
      if (window.location.hash !== '#whitepaper') return;
      openedFromLink.current = true;
      setProduct('factory');
      setWhitepaper(true);
      track('whitepaper_form_open');
    };
    openFromHash();
    window.addEventListener('hashchange', openFromHash);
    return () => window.removeEventListener('hashchange', openFromHash);
  }, []);
  // Once the form is rendered, bring it into view.
  useEffect(() => {
    if (!whitepaper || !openedFromLink.current) return;
    openedFromLink.current = false;
    detail.current?.scrollIntoView({ block: 'center', behavior: 'instant' });
  }, [whitepaper]);

  return (
    <section className="docs-section" id="resources">
      <h2>Get started</h2>

      <div className="gs-deploy">
        <div className="gs-rail" role="group" aria-label="Choose a product">
          {products.map((option, index) => (
            <Fragment key={option.id}>
              {option.group !== products[index - 1]?.group && (
                <div className="gs-rail__group">{option.group}</div>
              )}
              <button
                type="button"
                id={`${id}-${option.id}`}
                className={`gs-opt ${option.id === 'dstack' ? 'gs-opt--feat' : 'gs-opt--row'}${product === option.id ? ' gs-opt--on' : ''}`}
                aria-pressed={product === option.id}
                aria-controls={`${id}-detail`}
                onClick={() => {
                  setProduct(option.id);
                  setWhitepaper(false);
                  track('get_started_select', { product: option.id });
                }}
              >
                <span className="gs-opt__ic">{option.icon}</span>
                <span className="gs-opt__body">
                  <span className="gs-opt__name">{option.name}</span>
                  <span className="gs-opt__desc">{option.description}</span>
                </span>
              </button>
            </Fragment>
          ))}
        </div>

        <div className="gs-detail" ref={detail} id={`${id}-detail`} role="region" aria-labelledby={`${id}-${product}`}>
          {product === 'dstack' && (
            <ContentTabs
              ariaLabel="Install method"
              className="gs-box--install"
              tabs={installMethods.map(method => ({
                id: method.id,
                label: method.label,
                content: <ShellCode content={padYamlToLines(method.code, maxInstallLines)} />,
                footer,
              }))}
            />
          )}
          {product === 'factory' &&
            (whitepaper ? <WhitepaperForm onClose={closeWhitepaper} /> : <FactoryGetStartedBox footer={footer} />)}
          {product === 'sky' && <SkyGetStartedBox footer={footer} />}
        </div>
      </div>
    </section>
  );
}

function ProductFooter({ product, onWhitepaper, whitepaperButton }: {
  product: ProductId;
  onWhitepaper: () => void;
  whitepaperButton: Ref<ButtonProps.Ref>;
}) {
  if (product === 'dstack') {
    return (
      <>
        <span className="gs-foot__note">
          {highlightTerms('Set up the dstack server and bring your own compute')}
        </span>
        <div className="gs-foot__actions">
          <Button variant="primary" href={docsUrl('installation')} style={mainButtonStyle}>Install open-source</Button>
          <ViewDocsButton href={DOCS_URL} />
        </div>
      </>
    );
  }

  const isSky = product === 'sky';
  return (
    <>
      <span className="gs-foot__note">
        {highlightTerms(
          isSky
            ? 'All in dstack Factory, plus on-demand GPUs from our marketplace'
            : 'All in dstack, plus multi-tenancy, billing, and serverless',
        )}
      </span>
      <div className="gs-foot__actions">
        {!isSky && (
          <Button ref={whitepaperButton} onClick={onWhitepaper} iconName="download" iconAlign="right" style={mainButtonStyle}>
            Whitepaper
          </Button>
        )}
        <Button
          variant="primary"
          href={isSky ? 'https://sky.dstack.ai/' : 'https://calendly.com/dstackai/discovery-call'}
          target="_blank"
          iconName="external"
          iconAlign="right"
          style={mainButtonStyle}
        >
          {isSky ? 'Sign up' : 'Book a demo'}
        </Button>
      </div>
    </>
  );
}

// Keep padded snippets the same height across installation tabs.
function ShellCode({ content }: { content: string }) {
  return (
    <div className="code-snippet">
      <CodeView ariaLabel="Installation commands" content={content} highlight={shHighlight} />
    </div>
  );
}
