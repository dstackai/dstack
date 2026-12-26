import { matchRoutes } from 'react-router-dom';
import { product } from 'product';

import en from './locale/en.json';
import { router } from './router';

const MEASUREMENT_ID = process.env.GA_MEASUREMENT_ID;

const CLICKABLE = 'a, button, input, [role="menuitem"], [role="option"], [role="tab"]';
/** The texts of tiles, checkboxes, and toggles. Cloudscape switches the control without a click on its input. */
const SWITCH_TEXT = '[class*="awsui_tile-container"], [class*="awsui_label-wrapper"]';

type Messages = { [key: string]: string | Messages };

const getMessages = (messages: Messages): string[] =>
    Object.values(messages).flatMap((value) => (typeof value === 'string' ? value : getMessages(value)));

const getClicked = (target: Element): HTMLElement | null | undefined =>
    target.closest<HTMLElement>(CLICKABLE) ??
    target.closest(SWITCH_TEXT)?.closest(':has(input)')?.querySelector<HTMLElement>('input');

/** A dropdown is labelled by both its field's label and the chosen value, so the texts are kept apart. */
const getTexts = (element: HTMLElement): string[] => {
    const labelledBy = element.getAttribute('aria-labelledby')?.split(' ') ?? [];
    return [
        element.getAttribute('aria-label'),
        ...labelledBy.map((id) => document.getElementById(id)?.textContent),
        element instanceof HTMLInputElement ? element.labels?.[0]?.textContent : element.textContent,
    ].map((text) => text?.replace(/\s+/g, ' ').trim() ?? '');
};

const getControl = (element: HTMLElement): string => {
    if (element instanceof HTMLInputElement) return element.type;
    const icon = element.closest('[data-icon]')?.getAttribute('data-icon');
    return icon ?? element.getAttribute('role') ?? (element instanceof HTMLAnchorElement ? 'link' : 'button');
};

const getArea = (element: HTMLElement): string => {
    if (element.closest('[role="dialog"]')) return 'dialog';
    if (element.closest('#header')) return 'header';
    return element.closest('[data-area]')?.getAttribute('data-area') ?? 'page';
};

/** Links outside the console and dstack.ai are skipped: they can have run names, e.g. in a service's URL. */
const getLinkUrl = (element: HTMLElement): string | undefined => {
    const href = element.closest('a')?.href;
    if (!href) return;
    const { origin, pathname } = new URL(href);
    if (origin === 'https://dstack.ai') return origin + pathname;
    if (origin !== window.location.origin) return;
    const path = matchRoutes(router.routes, pathname)?.reduce((path, { route }) => route.path || path, '');
    return path && origin + path;
};

/** Sends each click as `ui_click`. Names and other user data are never sent: only the UI's own texts are. */
const trackClicks = () => {
    const uiTexts = new Set(getMessages(en));
    document.addEventListener(
        'click',
        ({ target }) => {
            const element = target instanceof Element && getClicked(target);
            if (!element) return;
            window.gtag?.('event', 'ui_click', {
                label: getTexts(element).find((text) => uiTexts.has(text)) ?? `(${getControl(element)})`,
                area: getArea(element),
                link_url: getLinkUrl(element),
            });
        },
        // Before the click navigates, so that the event has the page the click was made on.
        { capture: true },
    );
};

export const initAnalytics = () => {
    if (!product.isSky || !MEASUREMENT_ID) return;

    window.dataLayer = window.dataLayer || [];
    window.gtag = function () {
        // eslint-disable-next-line prefer-rest-params -- gtag expects an arguments object.
        window.dataLayer?.push(arguments);
    };
    window.gtag('js', new Date());
    window.gtag('set', {
        page_location: window.location.origin,
        page_referrer: '',
        page_title: 'dstack Sky',
    });
    // Enhanced Measurement must be disabled for the Sky stream.
    window.gtag('config', MEASUREMENT_ID, { send_page_view: false });

    let lastLocationKey: string | undefined;
    let previousPageLocation = '';
    const trackPageView = () => {
        const { location, matches, errors } = router.state;
        if (location.key === lastLocationKey) return;

        // Route templates exclude names, IDs, and OAuth query parameters.
        const path = errors ? '/404' : matches.reduce((path, { route }) => route.path || path, '/404');
        const pageLocation = window.location.origin + path;
        window.gtag?.('set', { page_location: pageLocation, page_referrer: previousPageLocation });
        window.gtag?.('event', 'page_view');
        previousPageLocation = pageLocation;
        lastLocationKey = location.key;
    };

    router.subscribe(trackPageView);
    trackPageView();
    trackClicks();

    const script = document.createElement('script');
    script.async = true;
    script.src = `https://www.googletagmanager.com/gtag/js?id=${MEASUREMENT_ID}`;
    document.head.appendChild(script);
};
