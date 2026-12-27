export type FormValues = {
    enabled: boolean;
    threshold: number;
    amount: number;
};

export interface IProps {
    username: string;
    autoTopUp: IAutoTopUp | null;
    defaultAmount: number;
    // Without a card, automatic top-up can only be switched off.
    card: IBillingCard | null | undefined;
    // Shows the settings without letting them be changed.
    readOnly?: boolean;
}
