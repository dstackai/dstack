import { API } from 'api';
import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react';

import fetchBaseQueryHeaders from 'libs/fetchBaseQueryHeaders';

export const volumeApi = createApi({
    reducerPath: 'volumeApi',
    baseQuery: fetchBaseQuery({
        prepareHeaders: fetchBaseQueryHeaders,
    }),

    tagTypes: ['Volume', 'Volumes'],

    endpoints: (builder) => ({
        getAllVolumes: builder.query<IVolume[], TVolumesListRequestParams>({
            query: (body) => {
                return {
                    url: API.VOLUME.LIST(),
                    method: 'POST',
                    body,
                };
            },

            providesTags: (result) =>
                result ? [...result.map(({ id }) => ({ type: 'Volumes' as const, id: id })), 'Volumes'] : ['Volumes'],
        }),

        getVolumeDetails: builder.query<IVolume, { projectName: string; volumeId: string }>({
            query: ({ projectName, volumeId }) => {
                return {
                    url: API.VOLUME.DETAILS(projectName),
                    method: 'POST',
                    body: { id: volumeId },
                };
            },

            providesTags: (result) => (result ? [{ type: 'Volume' as const, id: result.id }] : []),
        }),

        deleteVolumes: builder.mutation<void, { project_name: IProject['project_name']; names: IVolume['name'][] }>({
            query: ({ project_name, names }) => ({
                url: API.PROJECTS.VOLUMES_DELETE(project_name),
                method: 'POST',
                body: {
                    names,
                },
            }),

            invalidatesTags: () => ['Volume', 'Volumes'],
        }),
    }),
});

export const { useLazyGetAllVolumesQuery, useGetVolumeDetailsQuery, useDeleteVolumesMutation } = volumeApi;
