declare type TUserRole = 'user' | 'admin';
declare type TUserPermission = 'CAN_CREATE_PROJECTS';
declare type TUserPermissionKeys = 'can_create_projects';

declare type TGetUserListParams = TBaseRequestListParams & {
    return_total_count?: boolean;
    name_pattern?: string;
};

declare type TGetUserListResponse = {
    total_count: number;
    data: IUser[];
};

declare interface IUserResponseData {
    id: string;
    username: string;
    global_role: TUserRole;
    email: string | null;
    permissions: Record<TUserPermissionKeys, boolean>;
    created_at: string;
    active: boolean;
}

declare interface IUser {
    id: string;
    username: string;
    global_role: TUserRole;
    email: string | null;
    permissions: TUserPermission[];
    created_at: string;
    active: boolean;
}

declare interface IUserWithCreds extends IUser {
    creds: {
        token: string;
    };
}

declare interface IUserAuthData extends Pick<IUserWithCreds['creds'], 'token'> {}

declare interface IAutoTopUp {
    enabled: boolean;
    threshold: number;
    amount: number;
    status_message: string | null;
}

declare interface IBillingCard {
    brand: string;
    last4: string;
    // Whether the bank confirmed the card for automatic top-up.
    confirmed: boolean;
    // Whether the bank confirmed another card. Automatic top-up doesn't charge this one.
    changed: boolean;
}

declare interface IUserBillingInfo {
    balance: number;
    hourly_spending?: number;
    default_payment_amount: number;
    billing_history: IPayment[];
    auto_top_up: IAutoTopUp | null;
}
