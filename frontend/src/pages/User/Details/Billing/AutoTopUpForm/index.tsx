import React, { useState } from 'react';
import { useForm } from 'react-hook-form';
import { useTranslation } from 'react-i18next';

import { Alert, Box, Button, ConfirmationDialog, Container, FormField, FormToggle, Header, SpaceBetween } from 'components';

import { useNotifications } from 'hooks';
import { capitalize, getServerError, goToUrl } from 'libs';
import { useUserBillingSetAutoTopUpMutation } from 'services/user';

import { AmountField } from '../components/AmountField';
import { MINIMAL_AMOUNT } from '../PayForm';

import { FormValues, IProps } from './types';

// Matches the server's limit: what can be charged off-session without the user present.
const MAXIMAL_AMOUNT = 5000;
const NBSP = '\u00A0';

export const AutoTopUpForm: React.FC<IProps> = ({ username, autoTopUp, defaultAmount, card, readOnly }) => {
    const { t } = useTranslation();
    const [pushNotification] = useNotifications();
    const [valuesToConfirm, setValuesToConfirm] = useState<FormValues | null>(null);

    const [setAutoTopUp, { isLoading }] = useUserBillingSetAutoTopUpMutation();

    const {
        handleSubmit,
        control,
        reset,
        resetField,
        formState: { isDirty },
    } = useForm<FormValues>({
        // The form follows the saved settings, also when they are refetched.
        values: {
            // Another card isn't charged until the bank confirms it.
            enabled: (autoTopUp?.enabled ?? false) && !card?.changed,
            // eslint-disable-next-line @typescript-eslint/ban-ts-comment
            // @ts-ignore
            threshold: autoTopUp ? (autoTopUp.threshold / 100).toFixed(2) : '',
            // The owner is offered the default amount until one is saved.
            // eslint-disable-next-line @typescript-eslint/ban-ts-comment
            // @ts-ignore
            amount: autoTopUp || !readOnly ? ((autoTopUp?.amount ?? defaultAmount) / 100).toFixed(2) : '',
        },
    });

    // Without a payment method, automatic top-up can only be switched off.
    const isToggleDisabled = !readOnly && (isLoading || (!card && !autoTopUp?.enabled));
    const isAmountDisabled = !readOnly && (isLoading || !card);

    // The bank confirms one card and up to one amount.
    const isBankMessageShown =
        !card?.confirmed || !autoTopUp || Math.round(Number(valuesToConfirm?.amount ?? 0) * 100) > autoTopUp.amount;

    const pushError = (error: unknown) => {
        pushNotification({
            type: 'error',
            content: getServerError(error),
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
            .then(({ confirmation_url }) => {
                if (confirmation_url) {
                    // The settings are saved when the user returns from the bank's page.
                    goToUrl(confirmation_url);
                    return;
                }

                // The saved values become the defaults, so Save waits for the next change.
                reset({ enabled, threshold, amount });

                pushNotification({
                    type: 'success',
                    content: t('billing.auto_top_up_saved_message'),
                });
            })
            .catch((error) => {
                // So that the toggle doesn't show automatic top-up as enabled.
                resetField('enabled');
                pushError(error);
            });
    };

    const onSubmit = (values: FormValues) => {
        if (values.enabled) {
            setValuesToConfirm(values);
        } else {
            save(values);
        }
    };

    return (
        <div>
            <form onSubmit={handleSubmit(onSubmit)}>
                <Container
                    header={
                        <Header
                            variant="h2"
                            actions={
                                <FormToggle
                                    toggleLabel={t('billing.auto_top_up_enabled')}
                                    control={control}
                                    name="enabled"
                                    disabled={isToggleDisabled}
                                    readOnly={readOnly}
                                />
                            }
                        >
                            {t('billing.auto_top_up')}
                        </Header>
                    }
                >
                    <SpaceBetween direction="horizontal" size="l">
                        <AmountField
                            label={t('billing.threshold')}
                            description={t('billing.threshold_description')}
                            control={control}
                            name="threshold"
                            inputMode="numeric"
                            step={0.01}
                            disabled={isAmountDisabled}
                            readOnly={readOnly}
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
                            label={t('billing.top_up_amount')}
                            description={t('billing.auto_top_up_amount_description', {
                                min: MINIMAL_AMOUNT.toFixed(2),
                                max: MAXIMAL_AMOUNT.toFixed(2),
                            })}
                            control={control}
                            name="amount"
                            inputMode="numeric"
                            step={0.01}
                            disabled={isAmountDisabled}
                            readOnly={readOnly}
                            rules={{
                                required: t('validation.required'),

                                min: {
                                    value: MINIMAL_AMOUNT,
                                    message: t('billing.min_amount_error_message', { value: MINIMAL_AMOUNT }),
                                },

                                max: {
                                    value: MAXIMAL_AMOUNT,
                                    message: t('billing.max_amount_error_message', { value: MAXIMAL_AMOUNT }),
                                },

                                validate: (amount, { threshold }) =>
                                    Number(amount) >= Number(threshold) ||
                                    t('billing.auto_top_up_amount_below_threshold_error_message'),
                            }}
                        />

                        {!readOnly && (isDirty || isLoading) && (
                            // The empty label and description keep the button on the line of the inputs.
                            <FormField label={NBSP} description={NBSP}>
                                <Button loading={isLoading}>{t('common.save')}</Button>
                            </FormField>
                        )}
                    </SpaceBetween>

                    {!readOnly && !isDirty && autoTopUp?.enabled && card && !card.confirmed && (
                        <Box margin={{ top: 's' }}>
                            <Alert
                                type="warning"
                                action={
                                    <Button
                                        formAction="none"
                                        disabled={isLoading}
                                        onClick={() =>
                                            handleSubmit((values) => setValuesToConfirm({ ...values, enabled: true }))()
                                        }
                                    >
                                        {t('billing.auto_top_up_confirm_card')}
                                    </Button>
                                }
                            >
                                {t(
                                    card.changed
                                        ? 'billing.auto_top_up_card_changed'
                                        : 'billing.auto_top_up_card_not_confirmed',
                                )}
                            </Alert>
                        </Box>
                    )}
                </Container>
            </form>

            <ConfirmationDialog
                visible={valuesToConfirm !== null}
                title={t('billing.auto_top_up_confirm_title')}
                content={
                    <Box variant="span">
                        {t('billing.auto_top_up_confirm_message', {
                            threshold: Number(valuesToConfirm?.threshold ?? 0).toFixed(2),
                            amount: Number(valuesToConfirm?.amount ?? 0).toFixed(2),
                            card:
                                card && t('billing.payment_method_card', { brand: capitalize(card.brand), last4: card.last4 }),
                        })}{' '}
                        {isBankMessageShown && t('billing.auto_top_up_bank_message')}
                    </Box>
                }
                confirmButtonLabel={t('billing.auto_top_up_confirm_button')}
                onDiscard={() => setValuesToConfirm(null)}
                onConfirm={() => valuesToConfirm && save(valuesToConfirm)}
            />
        </div>
    );
};
