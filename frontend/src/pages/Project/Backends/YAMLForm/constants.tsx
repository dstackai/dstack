import React from 'react';
import { product } from 'product';

export const BILLING_HELP = {
    header: <h2>Billing</h2>,
    body: (
        <>
            <h4>Marketplace</h4>
            <p>
                You get compute from <code>dstack</code>'s marketplace without your own cloud account and pay for it via your{' '}
                <code>{product.name}</code> user billing.
            </p>
            <h4>BYOC</h4>
            <p>
                Bring your own cloud: you configure the backend with the credentials of your own cloud account and pay the cloud
                provider directly.
            </p>
            <h4>Switching</h4>
            <p>
                Switching to <code>Marketplace</code> deletes the stored credentials of your own cloud account. It isn't
                possible while the backend has active instances or volumes.
            </p>
            <p>
                Switching to <code>BYOC</code> doesn't affect running instances. They are billed via your{' '}
                <code>{product.name}</code> user billing until they are terminated.
            </p>
        </>
    ),
};

export const CONFIG_YAML_HELP_SKY = {
    header: <h2>Backend config</h2>,
    body: (
        <>
            <p>
                The backend config is defined in the YAML format. It specifies the backend's <code>type</code> and settings,{' '}
                such as <code>creds</code>, <code>regions</code>, and so on.
            </p>
            <p>
                If you want to use your own cloud account, configure <code>creds</code> and other settings according to the{' '}
                <a href={'https://dstack.ai/docs/concepts/backends'} target={'_blank'}>
                    documentation
                </a>
                . Example:
            </p>
            <p>
                <pre>
                    type: aws{'\n'}
                    creds:{'\n'}
                    {'  '}type: access_key{'\n'}
                    {'  '}access_key: AIZKISCVKUK{'\n'}
                    {'  '}secret_key: QSbmpqJIUBn1
                </pre>
            </p>
        </>
    ),
};

export const CONFIG_YAML_HELP_SELF_HOSTED = {
    header: <h2>Backend config</h2>,
    body: (
        <>
            <p>
                The backend config is defined in the YAML format. It specifies the backend's <code>type</code> and settings,
                such as <code>creds</code>, <code>regions</code>, and so on.
            </p>
            <p>Example:</p>
            <p>
                <pre>
                    type: aws{'\n'}
                    creds:{'\n'}
                    {'  '}type: access_key{'\n'}
                    {'  '}access_key: AIZKISCVKUK{'\n'}
                    {'  '}secret_key: QSbmpqJIUBn1
                </pre>
            </p>
            <p>
                Each backend type may support different properties. See the{' '}
                <a href={'https://dstack.ai/docs/concepts/backends'} target="_blank">
                    documentation
                </a>{' '}
                for more examples.
            </p>
        </>
    ),
};
