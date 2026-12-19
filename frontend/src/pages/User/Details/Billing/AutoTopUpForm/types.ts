export type FormValues = {
    enabled: boolean;
    threshold: number;
    amount: number;
};

export interface IProps {
    username: string;
    autoTopUp: IAutoTopUp | null;
    defaultAmount: number;
    // Without a payment method, automatic top-up can only be switched off.
    hasPaymentMethod: boolean;
    // Shows the settings without letting them be changed.
    readOnly?: boolean;
}
