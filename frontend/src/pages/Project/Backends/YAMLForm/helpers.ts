import jsYaml from 'js-yaml';

import { IProjectWizardForm } from '../../CreateWizard/types';

/** How a backend is billed: the same two options as in the project wizard. */
export type TBackendBilling = IProjectWizardForm['project_type'];

export const getMarketplaceConfigYaml = (type: string): string => `type: ${type}\ncreds:\n  type: dstack\n`;

export const isMarketplaceConfigYaml = (configYaml: string): boolean => {
    try {
        const config = jsYaml.load(configYaml) as { creds?: { type?: string } } | undefined;
        return config?.creds?.type === 'dstack';
    } catch {
        return false;
    }
};
