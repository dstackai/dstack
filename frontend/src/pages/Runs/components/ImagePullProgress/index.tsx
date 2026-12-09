import React from 'react';
import { useTranslation } from 'react-i18next';

import { Box, Popover } from 'components';

import { formatImagePullProgress, formatImagePullProgressParts } from 'libs/run';

import styles from './styles.module.scss';

export interface IProps {
    progress: IImagePullProgress;
}

/**
 * Shows image pull progress as `<extracted>/<downloaded>/<total><unit>`, like the CLI does,
 * with a popover that explains each number.
 */
export const ImagePullProgress: React.FC<IProps> = ({ progress }) => {
    const { t } = useTranslation();
    const { extracted, downloaded, total, unit } = formatImagePullProgressParts(progress);

    return (
        <Popover
            className={styles.popover}
            triggerType="text"
            position="top"
            size="small"
            content={
                <>
                    <Box>{t('projects.run.image_pull_progress.extracted', { value: extracted, unit })}</Box>
                    <Box>{t('projects.run.image_pull_progress.downloaded', { value: downloaded, unit })}</Box>
                    <Box>{t('projects.run.image_pull_progress.total', { value: total, unit })}</Box>
                </>
            }
        >
            {formatImagePullProgress(progress)}
        </Popover>
    );
};
