import { createElement, useEffect } from 'react';

// Animated pictures. They are built in dstack-visuals and hosted in https://github.com/dstackai/static-assets,
// like the other images: static-assets/images/dstack-hero-v1* and dstack-capacity-v1*. Each script defines the
// element of the same name, loads the pictures beside it and follows the theme of the page.
// To change a picture, publish the next -vN set there and point this at it.
// VITE_IMAGES_BASE loads them from another place, to try pictures that are not published yet.
const IMAGES_URL = import.meta.env.VITE_IMAGES_BASE ?? 'https://dstack.ai/static-assets/static-assets/images/';
const SCRIPTS = {
  'dstack-hero': 'dstack-hero-v1.js',
  'dstack-capacity': 'dstack-capacity-v1.js',
};

export function HostedVisual({ name }: { name: keyof typeof SCRIPTS }) {
  useEffect(() => {
    // Without the script the space stays empty and the page works as usual.
    import(/* @vite-ignore */ IMAGES_URL + SCRIPTS[name]).catch(() => {});
  }, [name]);

  return createElement(name);
}
