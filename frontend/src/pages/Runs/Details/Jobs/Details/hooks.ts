import { useParams } from 'react-router-dom';

import { useGetJobQuery } from 'services/run';

/**
 * Returns the job submission of the job details page.
 */
export const useJobSubmissionData = () => {
    const params = useParams();
    const projectName = params.projectName ?? '';
    const jobSubmissionId = params.jobSubmissionId ?? '';

    const query = useGetJobQuery({ project_name: projectName, id: jobSubmissionId });

    return { projectName, jobSubmissionId, ...query };
};
