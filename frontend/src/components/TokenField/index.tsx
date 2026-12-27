import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import Input from '@cloudscape-design/components/input';
import Popover from '@cloudscape-design/components/popover';
import StatusIndicator from '@cloudscape-design/components/status-indicator';

import { copyToClipboard } from 'libs';

import { Button } from '../Button';
import { TokenVisibilityButton } from '../TokenVisibilityButton';

import styles from './styles.module.scss';

export interface Props {
    token: string;
    disabled?: boolean;
}

export const TokenField: React.FC<Props> = ({ token, disabled }) => {
    const { t } = useTranslation();
    const [visible, setVisible] = useState(false);

    return (
        <div className={styles.tokenField}>
            <div className={styles.input}>
                <Input readOnly value={visible ? token : '•'.repeat(token.length)} ariaLabel={t('users.token')} />
            </div>

            <TokenVisibilityButton disabled={disabled} visible={visible} onChange={setVisible} />

            <Popover
                dismissButton={false}
                position="top"
                size="small"
                triggerType="custom"
                content={<StatusIndicator type="success">{t('users.token_copied')}</StatusIndicator>}
            >
                <Button
                    disabled={disabled}
                    formAction="none"
                    iconName="copy"
                    variant="normal"
                    ariaLabel={t('common.copy')}
                    onClick={() => copyToClipboard(token)}
                />
            </Popover>
        </div>
    );
};
