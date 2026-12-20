import React from 'react';
import { LinkProps } from '@cloudscape-design/components/link';

import { NavigateLink } from '../NavigateLink';

import styles from './styles.module.scss';

/**
 * The title link of a card. It is stretched over the card, so the whole card opens the link.
 */
export const CardLink: React.FC<LinkProps> = (props) => (
    <NavigateLink className={styles.cardLink} fontSize="inherit" {...props} />
);
