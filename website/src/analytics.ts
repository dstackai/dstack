// GA4 events. index.html loads gtag only off localhost, so on localhost these do nothing.
declare global {
  interface Window {
    gtag?: (...args: unknown[]) => void;
    loadAnalytics: () => void;
    'ga-disable-G-JX21114P7B'?: boolean;
  }
}

export function track(event: string, params?: Record<string, string>) {
  window.gtag?.('event', event, params);
}

// Follows the cookie notice's answer at once. Without a page reload, so that Google Analytics still sees
// where the visitor came from.
export function setAnalytics(on: boolean) {
  window['ga-disable-G-JX21114P7B'] = !on;
  if (on && !window.gtag) window.loadAnalytics();
  if (!on) {
    for (const name of document.cookie.match(/\b_ga\w*/g) ?? []) {
      document.cookie = `${name}=; domain=${location.hostname}; path=/; max-age=0`;
    }
  }
}
