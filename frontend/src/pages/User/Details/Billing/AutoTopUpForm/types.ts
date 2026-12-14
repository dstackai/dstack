export type FormValues = {
    enabled: boolean;
    threshold: number;
    amount: number;
};

export interface IProps {
    username: string;
    autoTopUp: IAutoTopUp | null;
    defaultAmount: number;
}
