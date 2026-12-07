import React, { useState } from 'react';
import Box from '@cloudscape-design/components/box';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';

export interface IProps {
    file: File;
    showImage?: boolean;
    truncateLength?: number;
}

export const FileEntry: React.FC<IProps> = ({ file, showImage = false, truncateLength = 20 }) => {
    const [imageData, setImageData] = useState<string>();

    const reader = new FileReader();
    reader.onload = (event) => {
        setImageData(event.target?.result as string);
    };
    reader.readAsDataURL(file);

    const ext = file.name.split('.').pop()!;
    const displayFileName =
        file.name.length - ext.length - 1 > truncateLength ? `${file.name.slice(0, truncateLength)}... .${ext}` : file.name;

    return (
        <SpaceBetween size="s" direction="horizontal">
            <StatusIndicator type="success" />
            {showImage && (
                <img
                    alt={file.name}
                    style={{
                        width: '5em',
                        height: '5em',
                        objectFit: 'cover',
                    }}
                    src={imageData}
                />
            )}
            <SpaceBetween size="xxxs">
                <Box>{displayFileName}</Box>
            </SpaceBetween>
        </SpaceBetween>
    );
};
