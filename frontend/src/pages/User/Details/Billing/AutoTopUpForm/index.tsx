import React, { useState } from 'react';
import { useForm } from 'react-hook-form';
import { useTranslation } from 'react-i18next';

import { Alert, Box, Button, ConfirmationDialog, FormToggle, Header, SpaceBetween } from 'components';

import { useNotifications } from 'hooks';
import { capitalize, getServerError, goToUrl } from 'libs';
import {
    useGetUserBillingCardQuery,
    useUserBillingPortalSessionMutation,
    useUserBillingSetAutoTopUpMutation,
} from 'services/user';

import { AmountField } from '../components/AmountField';
import { MINIMAL_AMOUNT } from '../PayForm';

import { FormValues, IProps } from './types';

// Matches the server's limit: what can be charged off-session without the user present.
const MAXIMAL_AMOUNT = 5000;

export const AutoTopUpForm: React.FC<IProps> = ({ username, autoTopUp, defaultAmount }) => {
    const { t } = useTranslation();
    const [pushNotification] = useNotifications();
    const [valuesToConfirm, setValuesToConfirm] = useState<FormValues | null>(null);

    const { data: card } = useGetUserBillingCardQuery({ username });
    const [setAutoTopUp, { isLoading }] = useUserBillingSetAutoTopUpMutation();
    const [billingPortal, { isLoading: isLoadingBillingPortal }] = useUserBillingPortalSessionMutation();

    const { handleSubmit, control } = useForm<FormValues>({
        defaultValues: {
            enabled: autoTopUp?.enabled ?? false,
            // eslint-disable-next-line @typescript-eslint/ban-ts-comment
            // @ts-ignore
            threshold: autoTopUp ? (autoTopUp.threshold / 100).toFixed(2) : '',
            // eslint-disable-next-line @typescript-eslint/ban-ts-comment
            // @ts-ignore
            amount: ((autoTopUp?.amount ?? defaultAmount) / 100).toFixed(2),
        },
    });

    const pushError = (error: unknown) => {
        pushNotification({
            type: 'error',
            content: t('common.server_error', { error: getServerError(error) }),
        });
    };

    const save = ({ enabled, threshold, amount }: FormValues) => {
        setValuesToConfirm(null);

        setAutoTopUp({
            username,
            enabled,
            // Because the server needs amount values as cents
            threshold: Math.round(threshold * 100),
            amount: Math.round(amount * 100),
        })
            .unwrap()
            .then(() => {
                pushNotification({
                    type: 'success',
                    content: t('billing.auto_top_up_saved_message'),
                });
            })
            .catch(pushError);
    };

    const onSubmit = (values: FormValues) => {
        if (values.enabled) {
            setValuesToConfirm(values);
        } else {
            save(values);
        }
    };

    const openBillingPortal = () => {
        billingPortal({ username })
            .unwrap()
            .then((data) => goToUrl(data.url))
            .catch(pushError);
    };

    return (
        <div>
            <Header
                variant="h2"
                description={
                    card ? t('billing.auto_top_up_card', { brand: capitalize(card.brand), last4: card.last4 }) : undefined
                }
                actions={
                    <Button formAction="none" loading={isLoadingBillingPortal} onClick={openBillingPortal}>
                        {t('billing.payment_method')}
                    </Button>
                }
            >
                {t('billing.auto_top_up')}
            </Header>

            <form onSubmit={handleSubmit(onSubmit)}>
                <SpaceBetween size="m">
                    {autoTopUp?.status_message && (
                        <Alert type="error" header={t('billing.auto_top_up_disabled_header')}>
                            {autoTopUp.status_message}
                        </Alert>
                    )}

                    <FormToggle
                        toggleLabel={t('billing.auto_top_up_enable')}
                        control={control}
                        name="enabled"
                        disabled={isLoading}
                        rules={{ deps: ['amount'] }}
                    />

                    <SpaceBetween direction="horizontal" size="l">
                        <AmountField
                            label={t('billing.threshold')}
                            description={t('billing.threshold_description')}
                            control={control}
                            name="threshold"
                            inputMode="numeric"
                            step={0.01}
                            disabled={isLoading}
                            rules={{
                                required: t('validation.required'),

                                min: {
                                    value: 0.01,
                                    message: t('billing.min_amount_error_message', { value: 0 }),
                                },

                                deps: ['amount'],
                            }}
                        />

                        <AmountField
                            label={t('billing.payment_amount')}
                            description={t('billing.auto_top_up_amount_description', {
                                min: MINIMAL_AMOUNT.toFixed(2),
                                max: MAXIMAL_AMOUNT.toFixed(2),
                            })}
                            control={control}
                            name="amount"
                            inputMode="numeric"
                            step={0.01}
                            disabled={isLoading}
                            rules={{
                                required: t('validation.required'),

                                min: {
                                    value: MINIMAL_AMOUNT,
                                    message: t('billing.min_amount_error_message', { value: MINIMAL_AMOUNT }),
                                },

                                // Checked only when enabling, so that settings saved before these limits
                                // can still be turned off as they are.
                                validate: (amount, { enabled, threshold }) => {
                                    if (!enabled) {
                                        return true;
                                    }

                                    if (Number(amount) > MAXIMAL_AMOUNT) {
                                        return t('billing.max_amount_error_message', { value: MAXIMAL_AMOUNT });
                                    }

                                    if (Number(amount) < Number(threshold)) {
                                        return t('billing.auto_top_up_amount_below_threshold_error_message');
                                    }

                                    return true;
                                },
                            }}
                        />
                    </SpaceBetween>

                    <Button loading={isLoading} disabled={isLoading}>
                        {t('common.save')}
                    </Button>
                </SpaceBetween>
            </form>

            <ConfirmationDialog
                visible={valuesToConfirm !== null}
                title={t('billing.auto_top_up_confirm_title')}
                content={
                    <Box variant="span">
                        {t('billing.auto_top_up_confirm_message', {
                            threshold: Number(valuesToConfirm?.threshold ?? 0).toFixed(2),
                            amount: Number(valuesToConfirm?.amount ?? 0).toFixed(2),
                        })}
                    </Box>
                }
                confirmButtonLabel={t('billing.auto_top_up_confirm_button')}
                onDiscard={() => setValuesToConfirm(null)}
                onConfirm={() => valuesToConfirm && save(valuesToConfirm)}
            />
        </div>
    );
};
