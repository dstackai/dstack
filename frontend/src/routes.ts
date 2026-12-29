import { buildRoute } from './libs';

export const ROUTES = {
    BASE: '/',
    LOGOUT: '/logout',

    AUTH: {
        GITHUB_CALLBACK: `/auth/github/callback`,
        OKTA_CALLBACK: `/auth/okta/callback`,
        ENTRA_CALLBACK: `/auth/entra/callback`,
        GOOGLE_CALLBACK: `/auth/google/callback`,
        TOKEN: `/auth/token`,
    },

    PROJECT: {
        LIST: '/projects',
        ADD: '/projects/add',
        DETAILS: {
            TEMPLATE: `/projects/:projectName`,
            FORMAT: (projectName: string) => buildRoute(ROUTES.PROJECT.DETAILS.TEMPLATE, { projectName }),
            SETTINGS: {
                TEMPLATE: `/projects/:projectName`,
                FORMAT: (projectName: string) => buildRoute(ROUTES.PROJECT.DETAILS.SETTINGS.TEMPLATE, { projectName }),
            },

            QUOTAS: {
                TEMPLATE: `/projects/:projectName/quotas`,
                FORMAT: (projectName: string) => buildRoute(ROUTES.PROJECT.DETAILS.QUOTAS.TEMPLATE, { projectName }),
            },

            EVENTS: {
                TEMPLATE: `/projects/:projectName/events`,
                FORMAT: (projectName: string) => buildRoute(ROUTES.PROJECT.DETAILS.EVENTS.TEMPLATE, { projectName }),
            },

            JOBS: {
                DETAILS: {
                    TEMPLATE: `/projects/:projectName/jobs/:jobSubmissionId`,
                    FORMAT: (projectName: string, jobSubmissionId: string) =>
                        buildRoute(ROUTES.PROJECT.DETAILS.JOBS.DETAILS.TEMPLATE, { projectName, jobSubmissionId }),
                    METRICS: {
                        TEMPLATE: `/projects/:projectName/jobs/:jobSubmissionId/metrics`,
                        FORMAT: (projectName: string, jobSubmissionId: string) =>
                            buildRoute(ROUTES.PROJECT.DETAILS.JOBS.DETAILS.METRICS.TEMPLATE, { projectName, jobSubmissionId }),
                    },
                    LOGS: {
                        TEMPLATE: `/projects/:projectName/jobs/:jobSubmissionId/logs`,
                        FORMAT: (projectName: string, jobSubmissionId: string) =>
                            buildRoute(ROUTES.PROJECT.DETAILS.JOBS.DETAILS.LOGS.TEMPLATE, { projectName, jobSubmissionId }),
                    },
                    EVENTS: {
                        TEMPLATE: `/projects/:projectName/jobs/:jobSubmissionId/events`,
                        FORMAT: (projectName: string, jobSubmissionId: string) =>
                            buildRoute(ROUTES.PROJECT.DETAILS.JOBS.DETAILS.EVENTS.TEMPLATE, { projectName, jobSubmissionId }),
                    },
                },
            },

            RUNS: {
                DETAILS: {
                    TEMPLATE: `/projects/:projectName/runs/:runId`,
                    FORMAT: (projectName: string, runId: string) =>
                        buildRoute(ROUTES.PROJECT.DETAILS.RUNS.DETAILS.TEMPLATE, { projectName, runId }),
                    METRICS: {
                        TEMPLATE: `/projects/:projectName/runs/:runId/metrics`,
                        FORMAT: (projectName: string, runId: string) =>
                            buildRoute(ROUTES.PROJECT.DETAILS.RUNS.DETAILS.METRICS.TEMPLATE, { projectName, runId }),
                    },
                    EVENTS: {
                        TEMPLATE: `/projects/:projectName/runs/:runId/events`,
                        FORMAT: (projectName: string, runId: string) =>
                            buildRoute(ROUTES.PROJECT.DETAILS.RUNS.DETAILS.EVENTS.TEMPLATE, { projectName, runId }),
                    },
                    LOGS: {
                        TEMPLATE: `/projects/:projectName/runs/:runId/logs`,
                        FORMAT: (projectName: string, runId: string) =>
                            buildRoute(ROUTES.PROJECT.DETAILS.RUNS.DETAILS.LOGS.TEMPLATE, { projectName, runId }),
                    },
                    INSPECT: {
                        TEMPLATE: `/projects/:projectName/runs/:runId/inspect`,
                        FORMAT: (projectName: string, runId: string) =>
                            buildRoute(ROUTES.PROJECT.DETAILS.RUNS.DETAILS.INSPECT.TEMPLATE, { projectName, runId }),
                    },
                },
            },
        },
        BACKEND: {
            ADD: {
                TEMPLATE: `/projects/:projectName/backends/add`,
                FORMAT: (projectName: string) => buildRoute(ROUTES.PROJECT.BACKEND.ADD.TEMPLATE, { projectName }),
            },
            EDIT: {
                TEMPLATE: `/projects/:projectName/backends/:backend`,
                FORMAT: (projectName: string, backendName: string) =>
                    buildRoute(ROUTES.PROJECT.BACKEND.EDIT.TEMPLATE, { projectName, backend: backendName }),
            },
        },
        GATEWAY: {
            ADD: {
                TEMPLATE: `/projects/:projectName/gateways/add`,
                FORMAT: (projectName: string) => buildRoute(ROUTES.PROJECT.GATEWAY.ADD.TEMPLATE, { projectName }),
            },
            EDIT: {
                TEMPLATE: `/projects/:projectName/gateways/:instance`,
                FORMAT: (projectName: string, instanceName: string) =>
                    buildRoute(ROUTES.PROJECT.GATEWAY.EDIT.TEMPLATE, { projectName, instance: instanceName }),
            },
        },
    },

    EVENTS: {
        LIST: '/events',
    },

    RUNS: {
        LIST: '/runs',
        LAUNCH: '/runs/launch',
        CREATE_DEV_ENV: '/runs/launch/template',
    },

    OFFERS: {
        LIST: '/offers',
    },

    MODELS: {
        LIST: '/models',
        // A model's name can have slashes, so it is the rest of the address, and the page's tab is a query parameter
        DETAILS: {
            TEMPLATE: `/projects/:projectName/models/*`,
            FORMAT: (projectName: string, modelName: string) => {
                const segments = modelName.split('/');
                // An empty part between slashes wouldn't survive in a path
                const name = segments.every(Boolean)
                    ? segments.map(encodeURIComponent).join('/')
                    : encodeURIComponent(modelName);

                return buildRoute(ROUTES.MODELS.DETAILS.TEMPLATE, { projectName }).replace('*', () => name);
            },
            EXPORTS: {
                TAB: 'exports',
                FORMAT: (projectName: string, modelName: string) =>
                    `${ROUTES.MODELS.DETAILS.FORMAT(projectName, modelName)}?tab=${ROUTES.MODELS.DETAILS.EXPORTS.TAB}`,
            },
            METERING: {
                TAB: 'metering',
                FORMAT: (projectName: string, modelName: string) =>
                    `${ROUTES.MODELS.DETAILS.FORMAT(projectName, modelName)}?tab=${ROUTES.MODELS.DETAILS.METERING.TAB}`,
            },
            CHAT: {
                TAB: 'chat',
                FORMAT: (projectName: string, modelName: string) =>
                    `${ROUTES.MODELS.DETAILS.FORMAT(projectName, modelName)}?tab=${ROUTES.MODELS.DETAILS.CHAT.TAB}`,
            },
        },
    },

    FLEETS: {
        LIST: '/fleets',
        ADD: {
            TEMPLATE: `/projects/:projectName/fleets/add`,
            FORMAT: (projectName: string) => buildRoute(ROUTES.FLEETS.ADD.TEMPLATE, { projectName }),
        },
        DETAILS: {
            TEMPLATE: `/projects/:projectName/fleets/:fleetId`,
            FORMAT: (projectName: string, fleetId: string) =>
                buildRoute(ROUTES.FLEETS.DETAILS.TEMPLATE, { projectName, fleetId }),
            EVENTS: {
                TEMPLATE: `/projects/:projectName/fleets/:fleetId/events`,
                FORMAT: (projectName: string, fleetId: string) =>
                    buildRoute(ROUTES.FLEETS.DETAILS.EVENTS.TEMPLATE, { projectName, fleetId }),
            },
            OFFERS: {
                TEMPLATE: `/projects/:projectName/fleets/:fleetId/offers`,
                FORMAT: (projectName: string, fleetId: string) =>
                    buildRoute(ROUTES.FLEETS.DETAILS.OFFERS.TEMPLATE, { projectName, fleetId }),
            },
            EXPORTS: {
                TEMPLATE: `/projects/:projectName/fleets/:fleetId/exports`,
                FORMAT: (projectName: string, fleetId: string) =>
                    buildRoute(ROUTES.FLEETS.DETAILS.EXPORTS.TEMPLATE, { projectName, fleetId }),
            },
            METERING: {
                TEMPLATE: `/projects/:projectName/fleets/:fleetId/metering`,
                FORMAT: (projectName: string, fleetId: string) =>
                    buildRoute(ROUTES.FLEETS.DETAILS.METERING.TEMPLATE, { projectName, fleetId }),
            },
            INSPECT: {
                TEMPLATE: `/projects/:projectName/fleets/:fleetId/inspect`,
                FORMAT: (projectName: string, fleetId: string) =>
                    buildRoute(ROUTES.FLEETS.DETAILS.INSPECT.TEMPLATE, { projectName, fleetId }),
            },
        },
    },

    INSTANCES: {
        LIST: '/instances',
        DETAILS: {
            TEMPLATE: `/projects/:projectName/instances/:instanceId`,
            FORMAT: (projectName: string, instanceId: string) =>
                buildRoute(ROUTES.INSTANCES.DETAILS.TEMPLATE, { projectName, instanceId }),
            EVENTS: {
                TEMPLATE: `/projects/:projectName/instances/:instanceId/events`,
                FORMAT: (projectName: string, instanceId: string) =>
                    buildRoute(ROUTES.INSTANCES.DETAILS.EVENTS.TEMPLATE, { projectName, instanceId }),
            },
            INSPECT: {
                TEMPLATE: `/projects/:projectName/instances/:instanceId/inspect`,
                FORMAT: (projectName: string, instanceId: string) =>
                    buildRoute(ROUTES.INSTANCES.DETAILS.INSPECT.TEMPLATE, { projectName, instanceId }),
            },
        },
    },

    VOLUMES: {
        LIST: '/volumes',
        DETAILS: {
            TEMPLATE: `/projects/:projectName/volumes/:volumeId`,
            FORMAT: (projectName: string, volumeId: string) =>
                buildRoute(ROUTES.VOLUMES.DETAILS.TEMPLATE, { projectName, volumeId }),
            EVENTS: {
                TEMPLATE: `/projects/:projectName/volumes/:volumeId/events`,
                FORMAT: (projectName: string, volumeId: string) =>
                    buildRoute(ROUTES.VOLUMES.DETAILS.EVENTS.TEMPLATE, { projectName, volumeId }),
            },
            INSPECT: {
                TEMPLATE: `/projects/:projectName/volumes/:volumeId/inspect`,
                FORMAT: (projectName: string, volumeId: string) =>
                    buildRoute(ROUTES.VOLUMES.DETAILS.INSPECT.TEMPLATE, { projectName, volumeId }),
            },
        },
    },

    PRESETS: {
        LIST: '/presets',
        DETAILS: {
            TEMPLATE: `/presets/:projectName/:presetId`,
            FORMAT: (projectName: string, presetId: string) =>
                buildRoute(ROUTES.PRESETS.DETAILS.TEMPLATE, { projectName, presetId }),
            DEPLOY: {
                TEMPLATE: `/presets/:projectName/:presetId/deploy`,
                FORMAT: (projectName: string, presetId: string) =>
                    buildRoute(ROUTES.PRESETS.DETAILS.DEPLOY.TEMPLATE, { projectName, presetId }),
            },
            INSPECT: {
                TEMPLATE: `/presets/:projectName/:presetId/inspect`,
                FORMAT: (projectName: string, presetId: string) =>
                    buildRoute(ROUTES.PRESETS.DETAILS.INSPECT.TEMPLATE, { projectName, presetId }),
            },
        },
    },

    USER: {
        LIST: '/users',
        ADD: '/users/add',
        DETAILS: {
            TEMPLATE: `/users/:userName`,
            FORMAT: (userName: string) => buildRoute(ROUTES.USER.DETAILS.TEMPLATE, { userName }),
        },
        EDIT: {
            TEMPLATE: `/users/:userName/edit`,
            FORMAT: (userName: string) => buildRoute(ROUTES.USER.EDIT.TEMPLATE, { userName }),
        },
        PROJECTS: {
            TEMPLATE: `/users/:userName/projects`,
            FORMAT: (userName: string) => buildRoute(ROUTES.USER.PROJECTS.TEMPLATE, { userName }),
        },
        EVENTS: {
            TEMPLATE: `/users/:userName/events`,
            FORMAT: (userName: string) => buildRoute(ROUTES.USER.EVENTS.TEMPLATE, { userName }),
        },
        PUBLIC_KEYS: {
            TEMPLATE: `/users/:userName/public-keys`,
            FORMAT: (userName: string) => buildRoute(ROUTES.USER.PUBLIC_KEYS.TEMPLATE, { userName }),
        },

        BILLING: {
            LIST: {
                TEMPLATE: `/users/:userName/billing`,
                FORMAT: (userName: string) => buildRoute(ROUTES.USER.BILLING.LIST.TEMPLATE, { userName }),
            },
            ADD_PAYMENT: {
                TEMPLATE: `/users/:userName/billing/payments/add`,
                FORMAT: (userName: string) => buildRoute(ROUTES.USER.BILLING.ADD_PAYMENT.TEMPLATE, { userName }),
            },
        },
    },

    BILLING: {
        BALANCE: '/billing',
    },
};
