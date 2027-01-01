import { createElement, useEffect } from 'react';

// The animated picture beside the headline. It is built in dstack-visuals and hosted in
// https://github.com/dstackai/static-assets, like the other images: static-assets/images/dstack-hero-v1*.
// The script defines the element <dstack-hero>, loads the pictures beside it and follows the theme of the page.
// To change the picture, publish the next -vN set there and point this at it.
const SCRIPT_URL = 'https://dstack.ai/static-assets/static-assets/images/dstack-hero-v1.js';

export function HeroVisual() {
  useEffect(() => {
    // Without the script the space stays empty and the page works as usual.
    import(/* @vite-ignore */ SCRIPT_URL).catch(() => {});
  }, []);

  return createElement('dstack-hero');
}
