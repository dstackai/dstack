export interface IBackendsTableItem {
    /** The backend type, or the key of the row that groups the not configured types. */
    name: string;
    /** Set if the backend is configured. */
    backend?: IProjectBackend;
    /** The not configured types, set on the row that groups them. */
    children?: IBackendsTableItem[];
}

export interface IProps {
    backends: IProjectBackend[];
    onClickAddBackend?: (type: string) => void;
    deleteBackends?: (backends: readonly IProjectBackend[] | IProjectBackend[]) => void;
    editBackend?: (backend: IProjectBackend) => void;
    isDisabledDelete?: boolean;
}
