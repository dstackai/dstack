import React, { useState } from 'react';
import { useForm } from 'react-hook-form';
import { useTranslation } from 'react-i18next';
import { product } from 'product';

import { Button, FormCodeEditor, FormField, FormTiles, FormUI, InfoLink, SpaceBetween } from 'components';

import { useHelpPanel } from 'hooks';

import { projectTypeOptions } from '../../CreateWizard/constants';
import { BILLING_HELP, CONFIG_YAML_HELP_SELF_HOSTED, CONFIG_YAML_HELP_SKY } from './constants';
import { getMarketplaceConfigYaml, TBackendBilling } from './helpers';

const INFO = product.hasBilling ? CONFIG_YAML_HELP_SKY : CONFIG_YAML_HELP_SELF_HOSTED;

interface IBackendForm extends IBackendConfigYaml {
    billing: TBackendBilling;
}

export interface IProps {
    /** The backend type if the marketplace offers it. With it, the form lets the user choose the billing. */
    marketplaceType?: string;
    initialBilling?: TBackendBilling;
    initialValues?: IBackendConfigYaml;
    loading?: boolean;
    onCancel: () => void;
    onApply?: (backend: IBackendConfigYaml) => Promise<IBackendConfigYaml | void>;
    onSubmit: (backend: IBackendConfigYaml) => Promise<IBackendConfigYaml | void>;
}

export const YAMLForm: React.FC<IProps> = ({
    marketplaceType,
    initialBilling = 'own_cloud',
    initialValues,
    onCancel,
    loading,
    onSubmit: onSubmitProp,
    onApply: onApplyProp,
}) => {
    const { t } = useTranslation();
    const [openHelpPanel] = useHelpPanel();
    const [isApplying, setIsApplying] = useState<boolean>(false);

    const { handleSubmit, control, watch } = useForm<IBackendForm>({
        defaultValues: { ...initialValues, billing: initialBilling },
    });

    const onSubmit = ({ billing, config_yaml }: IBackendForm) => {
        const submitCallback = isApplying && onApplyProp ? onApplyProp : onSubmitProp;
        const isMarketplace = marketplaceType && billing === 'gpu_marketplace';

        // The page reports the error.
        submitCallback({ config_yaml: isMarketplace ? getMarketplaceConfigYaml(marketplaceType) : config_yaml })
            .finally(() => setIsApplying(false))
            .catch(() => undefined);
    };

    return (
        <form onSubmit={handleSubmit(onSubmit)}>
            <FormUI
                actions={
                    <SpaceBetween direction="horizontal" size="xs">
                        <Button formAction="none" disabled={loading} variant="link" onClick={onCancel}>
                            {t('common.cancel')}
                        </Button>

                        {onApplyProp && (
                            <Button loading={loading} disabled={loading} onClick={() => setIsApplying(true)}>
                                {t('common.apply')}
                            </Button>
                        )}

                        <Button loading={loading} disabled={loading} variant="primary">
                            {t('common.save')}
                        </Button>
                    </SpaceBetween>
                }
            >
                <SpaceBetween direction="vertical" size="l">
                    {marketplaceType && (
                        <FormField
                            label={t('billing.title')}
                            description={t('projects.edit.billing_description')}
                            info={<InfoLink onFollow={() => openHelpPanel(BILLING_HELP)} />}
                        >
                            <FormTiles control={control} name="billing" items={projectTypeOptions} />
                        </FormField>
                    )}

                    {watch('billing') === 'own_cloud' && (
                        <FormCodeEditor
                            info={<InfoLink onFollow={() => openHelpPanel(INFO)} />}
                            control={control}
                            label={t('projects.edit.backend_config')}
                            description={t('projects.edit.backend_config_description')}
                            name="config_yaml"
                            language="yaml"
                            loading={loading}
                            editorContentHeight={600}
                        />
                    )}
                </SpaceBetween>
            </FormUI>
        </form>
    );
};
