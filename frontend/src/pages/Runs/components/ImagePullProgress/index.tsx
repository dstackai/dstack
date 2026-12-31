import React from 'react';
import { useTranslation } from 'react-i18next';

import { Box, Icon, Tooltip } from 'components';

import { formatImagePullProgress, formatImagePullProgressParts } from 'libs/run';

export interface IProps {
    progress: IImagePullProgress;
}

/** The length of the ring, drawn with a radius of 6 in the icon's 16 px box. */
const RING_LENGTH = 2 * Math.PI * 6;

/** A ring filled to the extracted share of the image, with the extracted, downloaded and total sizes on hover. */
export const ImagePullProgress: React.FC<IProps> = ({ progress }) => {
    const { t } = useTranslation();
    const { extracted, downloaded, total, unit } = formatImagePullProgressParts(progress);
    const extractedShare = progress.total_bytes ? Math.min(progress.extracted_bytes / progress.total_bytes, 1) : 0;

    return (
        <Tooltip
            content={
                <>
                    <Box>{t('projects.run.image_pull_progress.extracted', { value: extracted, unit })}</Box>
                    <Box>{t('projects.run.image_pull_progress.downloaded', { value: downloaded, unit })}</Box>
                    <Box>{t('projects.run.image_pull_progress.total', { value: total, unit })}</Box>
                </>
            }
        >
            <Icon
                ariaLabel={formatImagePullProgress(progress)}
                svg={
                    <svg viewBox="0 0 16 16" focusable="false" aria-hidden="true">
                        <g transform="rotate(-90 8 8)">
                            <circle cx="8" cy="8" r="6" opacity={0.25} />
                            <circle cx="8" cy="8" r="6" strokeDasharray={`${extractedShare * RING_LENGTH} ${RING_LENGTH}`} />
                        </g>
                    </svg>
                }
            />
        </Tooltip>
    );
};
