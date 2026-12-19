import React from 'react';
import { product } from 'product';

export const BACKENDS_HELP_SKY = {
    header: <h2>Backends</h2>,
    body: (
        <>
            <p>
                To use <code>dstack</code> with cloud providers, you have to configure backends.
            </p>
            <h4>Marketplace</h4>
            <p>
                By default, <code>{product.name}</code> includes a preset of backends that let you access compute from the{' '}
                <code>dstack</code> marketplace and pay through your <code>{product.name}</code> user billing. These backends
                show <code>dstack</code> in the <code>Credentials</code> column.
            </p>
            <h4>Your own cloud accounts</h4>
            <p>
                You can also configure custom backends to use your own cloud providers, either instead of or in addition to the
                default ones. These backends show the type of your credentials in the <code>Credentials</code> column, for
                example <code>api_key</code>.
            </p>
            <p>
                See the{' '}
                <a href={'https://dstack.ai/docs/concepts/backends'} target="_blank">
                    documentation
                </a>{' '}
                for the list of supported backends.
            </p>
        </>
    ),
};

export const BACKENDS_HELP_SELF_HOSTED = {
    header: <h2>Backends</h2>,
    body: (
        <>
            <p>
                To use <code>dstack</code> with cloud providers, you have to configure backends.
            </p>
            <p>
                The <code>Credentials</code> column shows the type of each backend's credentials, for example{' '}
                <code>api_key</code>.
            </p>
            <p>
                See the{' '}
                <a href={'https://dstack.ai/docs/concepts/backends'} target="_blank">
                    documentation
                </a>{' '}
                for the list of supported backends.
            </p>
        </>
    ),
};
