import React from 'react';
import Link from '@cloudscape-design/components/link';

export const CLI_INFO = {
    header: <h2>CLI</h2>,
    body: (
        <>
            <p>
                To use this project with your CLI, add it using the
                <a href={'https://dstack.ai/docs/reference/cli/dstack/project/'} target="_blank">
                    <code>dstack project add</code>
                </a>{' '}
                command.
            </p>
            <p>
                To learn how to install the CLI, refer to the{' '}
                <a href={'https://dstack.ai/docs/installation#cli'} target="_blank">
                    installation
                </a>{' '}
                guide.
            </p>
        </>
    ),
};

export const MARKETPLACE_FLEET_IMPORTS_INFO = {
    header: <h2>Marketplace fleet imports</h2>,
    body: (
        <>
            <p>
                A marketplace fleet is an SSH fleet of another project, exported with a <code>marketplace</code> policy. Allow
                admins of other projects to export such fleets to this project. This project&apos;s services with a model and a
                gateway can then run on their hosts. <code>dstack</code> meters the tokens, and the exporter is paid for the
                used compute per agreement with this project&apos;s owner.
            </p>
            <p>If you no longer allow marketplace fleet imports, existing imports stay until you delete them.</p>
            <p>
                To learn more, see the{' '}
                <Link href="https://dstack.ai/docs/concepts/exports/#marketplace" external>
                    documentation
                </Link>
                .
            </p>
        </>
    ),
};

export const TEMPLATES_REPO_INFO = {
    header: <h2>Templates</h2>,
    body: (
        <>
            <p>
                Specify a project-level templates Git repository URL. Templates from this repo are shown on the Launch page in
                Runs.
            </p>
            <p>If set, project templates override global templates configured on the server.</p>
            <p>
                See official examples in{' '}
                <Link href="https://github.com/dstackai/dstack-templates" external>
                    dstackai/dstack-templates
                </Link>
                .
            </p>
        </>
    ),
};
