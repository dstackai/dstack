import { product } from 'product';

// The new key signs users out of dstack Sky once.
export const AUTH_DATA_STORAGE_KEY = product.isSky ? 'authData-v2' : 'authData';
export const MODE_STORAGE_KEY = 'mode';
export const TUTORIAL_SHOW_STARTUP_STORAGE_KEY = 'tutorial-show-startup';
