declare type TMeteringGroupBy = 'day' | 'month' | 'project' | 'user';

declare type TMeteringListRequestParams = {
    start: string;
    end: string;
    group_by: TMeteringGroupBy[];
    model_project_name?: IProject['project_name'];
    model_name?: IModel['name'];
    project_name?: IProject['project_name'];
    user_name?: IUser['username'];
};

declare type TFleetMeteringListRequestParams = {
    start: string;
    end: string;
    group_by: ('day' | 'month' | 'model_project' | 'model')[];
    fleet_id: IFleet['id'];
};

declare interface IMeteringRow {
    day?: string | null;
    // The first day of the month
    month?: string | null;
    project_name?: string | null;
    user_name?: string | null;
    // Only in the rows of a fleet: the project that runs the model on the fleet
    model_project_name?: string | null;
    model_name?: string | null;
    input_tokens: number;
    cached_input_tokens: number;
    output_tokens: number;
    // In USD. Empty if none of the requests came through an export
    cost?: number | null;
}
