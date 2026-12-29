import { API } from 'api';
import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react';

import fetchBaseQueryHeaders from 'libs/fetchBaseQueryHeaders';

export const meteringApi = createApi({
    reducerPath: 'meteringApi',
    refetchOnMountOrArgChange: true,
    baseQuery: fetchBaseQuery({
        prepareHeaders: fetchBaseQueryHeaders,
    }),

    endpoints: (builder) => ({
        getMetering: builder.query<IMeteringRow[], TMeteringListRequestParams>({
            query: (body) => {
                return {
                    url: API.METERING.LIST(),
                    method: 'POST',
                    body,
                };
            },

            transformResponse: (response: { rows: IMeteringRow[] }) => response.rows,
        }),

        // The tokens served on a fleet that is exported with a `marketplace` policy
        getFleetMetering: builder.query<IMeteringRow[], TFleetMeteringListRequestParams>({
            query: (body) => {
                return {
                    url: API.METERING.FLEETS_LIST(),
                    method: 'POST',
                    body,
                };
            },

            transformResponse: (response: { rows: IMeteringRow[] }) => response.rows,
        }),
    }),
});

export const { useGetMeteringQuery, useLazyGetMeteringQuery, useGetFleetMeteringQuery } = meteringApi;
