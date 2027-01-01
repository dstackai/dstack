import { DstackVisual, type VisualProps } from './visual';

type Props = Omit<VisualProps, 'scene'>;
export const DataCenterDiagram = (props: Props) => <DstackVisual {...props} scene="datacenter" />;
