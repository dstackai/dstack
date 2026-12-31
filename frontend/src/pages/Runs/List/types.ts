/** A job shown under its run in the runs list. */
export interface IRunListJob {
    run: IRun;
    job: IJob;
}

/** A row of the runs list: a run, or a job of a run with several jobs. */
export type TRunListItem = IRun | IRunListJob;
