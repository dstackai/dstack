// GA4 events. index.html loads gtag only off localhost, so on localhost these do nothing.
declare global {
  interface Window {
    gtag?: (...args: unknown[]) => void;
  }
}

export function track(event: string, params?: Record<string, string>) {
  window.gtag?.('event', event, params);
}
