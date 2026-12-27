import React from 'react';
import { useTranslation } from 'react-i18next';

import { StatusIndicator, StatusIndicatorProps } from 'components';

import { getModelStatus } from '../../helpers';

import { IModelExtended, TModelStatus } from '../../List/types';

const STATUS_TYPES: Record<TModelStatus, StatusIndicatorProps.Type> = {
    active: 'success',
    provisioning: 'in-progress',
    not_available: 'stopped',
};

export const ModelStatus: React.FC<{ model: IModelExtended }> = ({ model }) => {
    const { t } = useTranslation();
    const status = getModelStatus(model);

    return (
        <StatusIndicator type={STATUS_TYPES[status]} colorOverride={status === 'provisioning' ? 'blue' : undefined}>
            {t(`models.statuses.${status}`)}
        </StatusIndicator>
    );
};
