import { formatImagePullProgress, getExtendedModelFromRun, getRunImagePullProgress } from './run';

const BASE_URL = 'https://gateway.example.com/exporter-proj';

const makeRun = (status: IRun['status']) =>
    ({
        id: 'run-id',
        project_name: 'exporter-proj',
        user: 'alice',
        submitted_at: '2026-12-03T09:02:00+00:00',
        status,
        run_spec: { run_name: 'qwen-service' },
        service: {
            url: '/proxy/services/exporter-proj/qwen-service/',
            model: { name: 'Qwen/Qwen3.6-27B-FP8', type: 'chat', base_url: BASE_URL },
        },
    }) as IRun;

describe('Model of a run', () => {
    test.each(['running', 'terminated'] as const)('the model of a %s run has the URL of the run', (status) => {
        const model = getExtendedModelFromRun(makeRun(status));

        expect(model?.endpoints).toEqual([{ project_name: 'exporter-proj', base_url: BASE_URL }]);
    });
});

const MB = 2 ** 20;
const GB = 2 ** 30;

describe('formatImagePullProgress', () => {
    test.each([
        ['mb_final', 300 * MB, 200 * MB, 500 * MB, true, '200/300/500MB'],
        ['mb_non_final', 300 * MB, 200 * MB, 500 * MB, false, '200/300/≥500MB'],
        ['gb_final', 1.5 * GB, 1 * GB, 2 * GB, true, '1.00/1.50/2.00GB'],
        ['gb_non_final', 1.5 * GB, 1 * GB, 2 * GB, false, '1.00/1.50/≥2.00GB'],
        ['gb_boundary', 0, 0, GB, true, '0.00/0.00/1.00GB'],
    ])('%s', (_, downloaded_bytes, extracted_bytes, total_bytes, is_total_bytes_final, expected) => {
        expect(formatImagePullProgress({ downloaded_bytes, extracted_bytes, total_bytes, is_total_bytes_final })).toBe(
            expected,
        );
    });
});

describe('getRunImagePullProgress', () => {
    const progress: IImagePullProgress = {
        downloaded_bytes: 300 * MB,
        extracted_bytes: 200 * MB,
        total_bytes: 500 * MB,
        is_total_bytes_final: true,
    };

    const makeJob = (status: TJobStatus) =>
        ({ job_submissions: [{ status: 'failed' }, { status, image_pull_progress: progress }] }) as IJob;

    const makeRunWithJobs = (jobs: IJob[]) => ({ jobs }) as IRun;

    test('a single-job run shows the progress of its pulling job', () => {
        expect(getRunImagePullProgress(makeRunWithJobs([makeJob('pulling')]))).toBe(progress);
    });

    test('a single-job run shows no progress once its job is running', () => {
        expect(getRunImagePullProgress(makeRunWithJobs([makeJob('running')]))).toBeNull();
    });

    test('a multi-job run shows no progress', () => {
        expect(getRunImagePullProgress(makeRunWithJobs([makeJob('pulling'), makeJob('pulling')]))).toBeNull();
    });
});
