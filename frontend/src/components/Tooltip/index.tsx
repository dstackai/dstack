import React, { useRef, useState } from 'react';
import TooltipGeneral from '@cloudscape-design/components/tooltip';

export interface IProps {
    content: React.ReactNode;
    children: React.ReactNode;
}

/** Shows `content` in a tooltip while the pointer is on `children`. */
export const Tooltip: React.FC<IProps> = ({ content, children }) => {
    const ref = useRef<HTMLSpanElement>(null);
    const [visible, setVisible] = useState(false);

    return (
        <span ref={ref} onMouseEnter={() => setVisible(true)} onMouseLeave={() => setVisible(false)}>
            {children}
            {visible && <TooltipGeneral content={content} getTrack={() => ref.current} onEscape={() => setVisible(false)} />}
        </span>
    );
};
