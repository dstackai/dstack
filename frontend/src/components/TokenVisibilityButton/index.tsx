import React from 'react';
import { useTranslation } from 'react-i18next';

import { Button, IProps as ButtonProps } from '../Button';

import { ReactComponent as EyeIcon } from 'assets/icons/eye.svg';
import { ReactComponent as EyeOffIcon } from 'assets/icons/eye-off.svg';

export interface Props {
    visible: boolean;
    onChange: (visible: boolean) => void;
    variant?: ButtonProps['variant'];
    disabled?: boolean;
}

export const TokenVisibilityButton: React.FC<Props> = ({ visible, onChange, variant = 'normal', disabled }) => {
    const { t } = useTranslation();

    return (
        <Button
            formAction="none"
            variant={variant}
            disabled={disabled}
            iconSvg={visible ? <EyeOffIcon /> : <EyeIcon />}
            ariaLabel={visible ? t('common.hide_token') : t('common.show_token')}
            onClick={() => onChange(!visible)}
        />
    );
};
