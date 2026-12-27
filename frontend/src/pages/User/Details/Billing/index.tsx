import React, { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams, useSearchParams } from 'react-router-dom';
import { formatDuration } from 'date-fns';

import {
    Alert,
    Box,
    Button,
    ColumnLayout,
    Container,
    Header,
    Hotspot,
    Loader,
    Modal,
    SpaceBetween,
    StatusIndicator,
} from 'components';
import { PermissionGuard } from 'components/PermissionGuard';
import { HotspotIds } from 'layouts/AppLayout/TutorialPanel/constants';

import { useAppSelector, useBreadcrumbs, useNotifications } from 'hooks';
import { capitalize, centsToFormattedString, getServerError, goToUrl } from 'libs';
import { ROUTES } from 'routes';
import {
    useGetUserBillingCardQuery,
    useGetUserBillingInfoQuery,
    useUserBillingCheckoutSessionMutation,
    useUserBillingConfirmAutoTopUpMutation,
    useUserBillingPortalSessionMutation,
    useUserBillingSetAutoTopUpMutation,
} from 'services/user';
import { GlobalUserRole } from 'types';

import { selectUserName } from 'App/slice';

import { CreditsHistory } from '../CreditsHistory';
import { Payments } from '../Payments';
import { AutoTopUpForm } from './AutoTopUpForm';
import { MINIMAL_AMOUNT, PayForm } from './PayForm';

import { FormValues } from './PayForm/types';

const LOW_BALANCE_HOURS = 24;

const formatHours = (hours: number): string => {
    if (hours < 1) {
        return 'less than an hour';
    }

    if (hours >= 24 * 365) {
        return 'more than a year';
    }

    return `about ${formatDuration(hours < 48 ? { hours: Math.floor(hours) } : { days: Math.floor(hours / 24) })}`;
};

export const Billing: React.FC = () => {
    const { t } = useTranslation();
    const [pushNotification] = useNotifications();
    const [searchParams, setSearchParams] = useSearchParams();
    const [showPaymentModal, setShowPaymentModal] = useState(false);
    const userName = useAppSelector(selectUserName) ?? '';
    const params = useParams();
    const paramUserName = params.userName ?? '';

    const isCurrentUser = userName === paramUserName;

    const [confirmAutoTopUp, { isLoading: isLoadingConfirmation }] = useUserBillingConfirmAutoTopUpMutation();
    const confirmationStarted = useRef(false);
    // The page loads after the confirmation. A request that started before it would show the old settings.
    const isConfirming = searchParams.has('setup_intent') || isLoadingConfirmation;

    const { data, isLoading } = useGetUserBillingInfoQuery({ username: paramUserName }, { skip: isConfirming });
    const [billingCheckout, { isLoading: isLoadingBillingCheckout }] = useUserBillingCheckoutSessionMutation();
    // The card is null if there is no saved card.
    const {
        data: card,
        isLoading: isLoadingCard,
        error: cardError,
    } = useGetUserBillingCardQuery({ username: paramUserName }, { skip: isConfirming });
    const [billingPortal, { isLoading: isLoadingBillingPortal }] = useUserBillingPortalSessionMutation();
    const [setAutoTopUp] = useUserBillingSetAutoTopUpMutation();

    useBreadcrumbs([
        {
            text: t('navigation.account'),
            href: ROUTES.USER.LIST,
        },
        {
            text: paramUserName,
            href: ROUTES.USER.DETAILS.FORMAT(paramUserName),
        },
    ]);

    useEffect(() => {
        if (searchParams.get('payment_status') === 'success') {
            pushNotification({
                type: 'success',
                content: t('billing.payment_success_message'),
            });
            setSearchParams({});
        }

        // Stripe adds it when it returns the user from the bank's page, also if the bank refused.
        const setupIntent = searchParams.get('setup_intent');

        // A confirmation is single-use, including when StrictMode replays this effect.
        if (setupIntent && !confirmationStarted.current) {
            confirmationStarted.current = true;
            confirmAutoTopUp({ username: paramUserName, setup_intent: setupIntent })
                .unwrap()
                .then(() => {
                    pushNotification({
                        type: 'success',
                        content: t('billing.auto_top_up_saved_message'),
                    });
                })
                .catch((error) => {
                    pushNotification({
                        type: 'error',
                        content: getServerError(error),
                    });
                });
            setSearchParams({}, { replace: true });
        }
    }, []);

    const onSubmitPayment = ({ amount }: FormValues) => {
        billingCheckout({
            username: paramUserName,
            // Because the server needs amount value as cents
            amount: amount * 100,
        })
            .unwrap()
            .then((data) => goToUrl(data.url))
            .catch((error) => {
                pushNotification({
                    type: 'error',
                    content: t('common.server_error', { error: getServerError(error) }),
                });
            })
            .finally(closeModal);
    };

    const openBillingPortal = () => {
        billingPortal({ username: paramUserName })
            .unwrap()
            .then((data) => goToUrl(data.url))
            .catch((error) => {
                pushNotification({
                    type: 'error',
                    content: t('common.server_error', { error: getServerError(error) }),
                });
            });
    };

    // Saving the settings clears the reason automatic top-up was disabled.
    const dismissStatusMessage = () => {
        if (!data?.auto_top_up) {
            return;
        }

        const { enabled, threshold, amount } = data.auto_top_up;

        setAutoTopUp({ username: paramUserName, enabled, threshold, amount })
            .unwrap()
            .catch((error) => {
                pushNotification({
                    type: 'error',
                    content: t('common.server_error', { error: getServerError(error) }),
                });
            });
    };

    const renderBalanceDuration = () => {
        // Less than half a cent would show as $0.00.
        if (!data || data.balance <= 0 || !data.hourly_spending || data.hourly_spending < 0.5) {
            return null;
        }

        const { balance, hourly_spending, auto_top_up } = data;
        const isAutoTopUpEnabled = auto_top_up?.enabled && !card?.changed;
        const hours = Math.max(balance - (isAutoTopUpEnabled ? auto_top_up.threshold : 0), 0) / hourly_spending;
        const text = t(isAutoTopUpEnabled ? 'billing.balance_next_auto_top_up' : 'billing.balance_duration', {
            duration: formatHours(hours),
            hourly_spending: centsToFormattedString(hourly_spending, '$'),
        });

        if (!isAutoTopUpEnabled && hours < LOW_BALANCE_HOURS) {
            return (
                <div>
                    <StatusIndicator type="warning">{text}</StatusIndicator>
                </div>
            );
        }

        return <Box color="text-body-secondary">{text}</Box>;
    };

    const makePaymentClick = () => {
        setShowPaymentModal(true);
    };

    const closeModal = () => {
        setShowPaymentModal(false);
    };

    if (isConfirming) {
        return (
            <Container>
                <Loader />
            </Container>
        );
    }

    return (
        <SpaceBetween size="l">
            <Container>
                <ColumnLayout columns={2} variant="text-grid">
                    <div>
                        <Header
                            variant="h2"
                            actions={
                                data &&
                                isCurrentUser && (
                                    <Hotspot renderHotspot={!showPaymentModal} hotspotId={HotspotIds.ADD_TOP_UP_BALANCE}>
                                        <Button formAction="none" onClick={makePaymentClick}>
                                            {t('billing.top_up')}
                                        </Button>
                                    </Hotspot>
                                )
                            }
                        >
                            {t('billing.balance')}
                        </Header>

                        {isLoading && <Loader />}

                        {data && <Box variant="awsui-value-large">{centsToFormattedString(data?.balance ?? 0, '$')}</Box>}

                        {renderBalanceDuration()}
                    </div>

                    <div>
                        <Header
                            variant="h2"
                            actions={
                                isCurrentUser &&
                                card !== undefined && (
                                    <Button formAction="none" loading={isLoadingBillingPortal} onClick={openBillingPortal}>
                                        {card ? t('billing.change_payment_method') : t('common.add')}
                                    </Button>
                                )
                            }
                        >
                            {t('billing.payment_method')}
                        </Header>

                        {isLoadingCard && <StatusIndicator type="loading">{t('common.loading')}</StatusIndicator>}

                        {!isLoadingCard && (
                            <SpaceBetween size="xs">
                                {card && (
                                    <Box>
                                        {t('billing.payment_method_card', { brand: capitalize(card.brand), last4: card.last4 })}
                                    </Box>
                                )}

                                {card === null && (
                                    <Box color="text-status-inactive">{t('billing.payment_method_not_added')}</Box>
                                )}

                                {card === undefined && cardError && (
                                    <Alert type="error">{t('common.server_error', { error: getServerError(cardError) })}</Alert>
                                )}

                                {data?.auto_top_up?.status_message && (
                                    <Alert
                                        type="error"
                                        dismissible={isCurrentUser}
                                        dismissAriaLabel={t('common.dismiss')}
                                        onDismiss={dismissStatusMessage}
                                    >
                                        {t('billing.auto_top_up_disabled_message', {
                                            message: data.auto_top_up.status_message,
                                        })}
                                    </Alert>
                                )}
                            </SpaceBetween>
                        )}
                    </div>
                </ColumnLayout>
            </Container>

            {data && (
                <AutoTopUpForm
                    username={paramUserName}
                    autoTopUp={data.auto_top_up}
                    defaultAmount={data.default_payment_amount}
                    card={card}
                    readOnly={!isCurrentUser}
                />
            )}

            <Payments
                payments={data?.billing_history ?? []}
                isLoading={isLoading}
                tableHeaderContent={<Header variant="h2">{t('billing.billing_history')}</Header>}
            />

            <PermissionGuard allowedGlobalRoles={[GlobalUserRole.ADMIN]}>
                <CreditsHistory username={paramUserName} />
            </PermissionGuard>

            {showPaymentModal && (
                <Modal onDismiss={closeModal} visible closeAriaLabel="Close modal" header={t(`billing.top_up_balance`)}>
                    {data && (
                        <PayForm
                            isLoading={isLoadingBillingCheckout}
                            onCancel={closeModal}
                            onSubmit={onSubmitPayment}
                            defaultValues={{
                                // Todo решить с типама формы
                                // eslint-disable-next-line @typescript-eslint/ban-ts-comment
                                // @ts-ignore
                                amount: (data?.default_payment_amount / 100).toFixed(2) ?? MINIMAL_AMOUNT.toFixed(2),
                            }}
                        />
                    )}
                </Modal>
            )}
        </SpaceBetween>
    );
};
